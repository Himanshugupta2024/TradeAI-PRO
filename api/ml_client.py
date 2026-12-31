"""
TradeAI Pro — Client for Dedicated ML Inference Sidecar (Box B).
Serializes trailing OHLCV bars using pandas JSON split format to preserve exact
types and naive-IST datetime semantics without network data fetching on Box B.
"""
from __future__ import annotations

import asyncio
import io
import logging
import os
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional

import httpx
import pandas as pd

logger = logging.getLogger(__name__)

ML_SIDECAR_URL = os.environ.get("ML_SIDECAR_URL", "").rstrip("/")
ML_INTERNAL_TOKEN = os.environ.get("ML_INTERNAL_TOKEN", "")
# Allow sufficient headroom for Render Box B cross-region inference & model deserialization
ML_SIDECAR_TIMEOUT_SEC = float(os.environ.get("ML_SIDECAR_TIMEOUT_SEC", "10.0"))
ML_SIDECAR_COOLDOWN_SEC = float(os.environ.get("ML_SIDECAR_COOLDOWN_SEC", "60.0"))
ML_SIDECAR_FAILURES_TO_TRIP = int(os.environ.get("ML_SIDECAR_FAILURES_TO_TRIP", "2"))
ML_SIDECAR_HEALTH_TTL_SEC = float(os.environ.get("ML_SIDECAR_HEALTH_TTL_SEC", "30.0"))
ML_SIDECAR_HEALTH_TIMEOUT_SEC = float(os.environ.get("ML_SIDECAR_HEALTH_TIMEOUT_SEC", "2.5"))

# Persistent HTTP clients with connection pooling to eliminate TCP/TLS handshake latency
_LIMITS = httpx.Limits(max_keepalive_connections=5, max_connections=10, keepalive_expiry=30.0)
_sync_client: Optional[httpx.Client] = None
_async_client: Optional[httpx.AsyncClient] = None
_last_warn_time: float = 0.0
_consecutive_failures: int = 0
_cooldown_until: float = 0.0
_last_error: Optional[str] = None
_last_inference_at: Optional[str] = None
_health_lock = threading.Lock()
_health_cache: Dict[str, tuple[float, Dict[str, Any]]] = {}


def reset_ml_sidecar_state() -> None:
    """Reset in-process ML sidecar circuit breaker, health probe cache, and warn throttle state."""
    global _last_warn_time, _consecutive_failures, _cooldown_until, _last_error, _last_inference_at
    _last_warn_time = 0.0
    _consecutive_failures = 0
    _cooldown_until = 0.0
    _last_error = None
    _last_inference_at = None
    with _health_lock:
        _health_cache.clear()


def get_ml_sidecar_diagnostics() -> Dict[str, Any]:
    """Return non-blocking in-process diagnostics for Box B sidecar health/errors."""
    remaining = max(0.0, round(_cooldown_until - time.monotonic(), 1)) if _is_circuit_open() else 0.0
    return {
        "circuit_open": _is_circuit_open(),
        "cooldown_remaining_sec": remaining,
        "consecutive_failures": _consecutive_failures,
        "timeout_sec": ML_SIDECAR_TIMEOUT_SEC,
        "last_error": _last_error,
        "last_inference_at": _last_inference_at,
    }


def _is_circuit_open() -> bool:
    return time.monotonic() < _cooldown_until


def _record_sidecar_success() -> None:
    global _consecutive_failures, _cooldown_until, _last_error, _last_inference_at
    _consecutive_failures = 0
    _cooldown_until = 0.0
    _last_error = None
    _last_inference_at = datetime.now(timezone.utc).isoformat()


def probe_sidecar_health_sync(
    timeout: Optional[float] = None,
    force: bool = False,
) -> Dict[str, Any]:
    """Probe Box B `/health` with a short TTL cache so telemetry reflects live reachability."""
    now_iso = datetime.now(timezone.utc).isoformat()
    if os.environ.get("SERVICE_ROLE") == "ml_sidecar":
        return {
            "configured": False,
            "reachable": False,
            "models_ready": False,
            "models": {},
            "probe_error": "self_role",
            "checked_at": now_iso,
            "cached": False,
        }

    url = os.environ.get("ML_SIDECAR_URL", ML_SIDECAR_URL).rstrip("/")
    if not url:
        return {
            "configured": False,
            "reachable": False,
            "models_ready": False,
            "models": {},
            "probe_error": None,
            "checked_at": None,
            "cached": False,
        }

    if _is_circuit_open():
        return {
            "configured": True,
            "reachable": False,
            "models_ready": False,
            "models": {},
            "probe_error": _last_error or "circuit_open",
            "checked_at": now_iso,
            "cached": False,
        }

    ttl = max(0.0, ML_SIDECAR_HEALTH_TTL_SEC)
    now_mono = time.monotonic()
    if not force and ttl > 0.0:
        with _health_lock:
            cached_entry = _health_cache.get(url)
            if cached_entry is not None and (now_mono - cached_entry[0]) < ttl:
                result = dict(cached_entry[1])
                result["cached"] = True
                return result

    to = timeout if timeout is not None else ML_SIDECAR_HEALTH_TIMEOUT_SEC
    reachable = False
    models_ready = False
    models_map: Dict[str, bool] = {}
    probe_error: Optional[str] = None
    try:
        client = _get_sync_client(to)
        resp = client.get(f"{url}/health", timeout=to)
        if resp.status_code == 200:
            h_data = resp.json()
            if isinstance(h_data, dict) and h_data.get("status") in ("ok", "healthy", "alive"):
                reachable = True
                models_ready = bool(h_data.get("models_ready", False))
                raw_models = h_data.get("models")
                if isinstance(raw_models, dict):
                    nested = raw_models.get("models")
                    src_map = nested if isinstance(nested, dict) else raw_models
                    for k in ("xgboost", "lightgbm", "lstm", "logistic", "meta_learner", "calibrator"):
                        if k in src_map:
                            models_map[k] = bool(src_map[k])
            else:
                probe_error = "invalid_health_payload"
        else:
            probe_error = f"HTTP {resp.status_code}"
    except Exception as exc:
        probe_error = f"{type(exc).__name__}: {exc}"[:120]
        logger.debug("[ML-Sidecar] Health probe failed for %s: %s", url, exc)

    result = {
        "configured": True,
        "reachable": reachable,
        "models_ready": models_ready,
        "models": models_map,
        "probe_error": probe_error,
        "checked_at": now_iso,
        "cached": False,
    }
    with _health_lock:
        _health_cache[url] = (time.monotonic(), dict(result))
    return result


def _record_sidecar_failure(symbol: str, exc: Exception) -> None:
    global _consecutive_failures, _cooldown_until, _last_error
    _consecutive_failures += 1
    _last_error = f"{type(exc).__name__}: {exc}"[:160]
    threshold = max(1, ML_SIDECAR_FAILURES_TO_TRIP)
    if _consecutive_failures >= threshold:
        _cooldown_until = time.monotonic() + max(1.0, ML_SIDECAR_COOLDOWN_SEC)
    _log_sidecar_failure(symbol, exc)


def _get_sync_client(timeout: float) -> httpx.Client:
    global _sync_client
    if _sync_client is None or _sync_client.is_closed:
        _sync_client = httpx.Client(timeout=timeout, limits=_LIMITS)
    return _sync_client


def _get_async_client(timeout: float) -> httpx.AsyncClient:
    global _async_client
    if _async_client is None or _async_client.is_closed:
        _async_client = httpx.AsyncClient(timeout=timeout, limits=_LIMITS)
    return _async_client


def _log_sidecar_failure(symbol: str, exc: Exception) -> None:
    """Rate-limited warning logging (max once per 60s) so sidecar outages stay visible."""
    global _last_warn_time
    now = time.monotonic()
    if now - _last_warn_time > 60.0:
        logger.warning("[ML-Sidecar] Remote inference failed for %s (throttled 60s): %s", symbol, exc)
        _last_warn_time = now
    else:
        logger.debug("[ML-Sidecar] Remote inference failed for %s: %s", symbol, exc)


def serialize_df(df: pd.DataFrame, max_rows: int = 250) -> str:
    """
    Serialize trailing bars of a DataFrame to JSON using orient='split'.
    Defaults to 250 rows to preserve EMA-200, MACD, and long-window feature validity.
    """
    subset = df.tail(max_rows)
    return subset.to_json(orient="split", date_format="iso")


def deserialize_df(df_json: str) -> pd.DataFrame:
    """Reconstruct DataFrame from split JSON format."""
    return pd.read_json(io.StringIO(df_json), orient="split")


def _build_infer_request(
    symbol: str,
    df: pd.DataFrame,
    timeout: Optional[float],
    force_refresh: bool = False,
) -> Optional[tuple[str, dict[str, Any], dict[str, str], float]]:
    if os.environ.get("SERVICE_ROLE") == "ml_sidecar":
        return None  # Recursion guard: Box B must never call itself
    url = os.environ.get("ML_SIDECAR_URL", ML_SIDECAR_URL).rstrip("/")
    if not url or _is_circuit_open():
        return None
    to = timeout or ML_SIDECAR_TIMEOUT_SEC
    token = os.environ.get("ML_INTERNAL_TOKEN", ML_INTERNAL_TOKEN)
    headers = {"X-Internal-Token": token} if token else {}
    payload = {
        "symbol": symbol,
        "df_json": serialize_df(df),
        "offline": True,
        "force_refresh": bool(force_refresh),
    }
    return f"{url}/infer", payload, headers, to


def _parse_infer_response(symbol: str, resp: httpx.Response) -> tuple[Optional[Dict[str, Any]], bool]:
    """Return (result_or_none, should_retry_transient)."""
    global _last_error
    if resp.status_code == 200:
        data = resp.json()
        if isinstance(data, dict):
            model_source = str(data.get("model_source") or data.get("source") or "UNKNOWN")
            data["model_source"] = model_source
            data["worker_source"] = "ML_SIDECAR"
            if model_source not in ("STATISTICAL_ML_GATED", "STATISTICAL_FALLBACK", "FALLBACK", "UNAVAILABLE"):
                data["source"] = "ML_SIDECAR"
            _record_sidecar_success()
            return data, False
    if resp.status_code in (502, 503):
        _last_error = f"HTTP {resp.status_code} (transient wake/unavailable)"
        return None, True
    err_detail = (resp.text or "")[:120].strip()
    _last_error = f"HTTP {resp.status_code}: {err_detail}"
    _log_sidecar_failure(symbol, RuntimeError(f"HTTP {resp.status_code}: {err_detail}"))
    if resp.status_code >= 500:
        _record_sidecar_failure(symbol, RuntimeError(f"HTTP {resp.status_code}"))
    return None, False


def infer_remote_sync(
    symbol: str,
    df: pd.DataFrame,
    timeout: Optional[float] = None,
    force_refresh: bool = False,
) -> Optional[Dict[str, Any]]:
    """Synchronous HTTP call to the ML Sidecar with wake retry and cooldown circuit breaker."""
    try:
        req = _build_infer_request(symbol, df, timeout, force_refresh=force_refresh)
    except Exception as exc:
        _record_sidecar_failure(symbol, exc)
        return None
    if req is None:
        return None
    endpoint, payload, headers, to = req

    client = _get_sync_client(to)
    for attempt in range(2):
        try:
            resp = client.post(endpoint, json=payload, headers=headers, timeout=to)
            parsed, should_retry = _parse_infer_response(symbol, resp)
            if parsed is not None or not should_retry:
                return parsed
            if attempt == 0:
                time.sleep(0.4)
                continue
            _record_sidecar_failure(symbol, RuntimeError(f"HTTP {resp.status_code}"))
            return None
        except httpx.ConnectError as exc:
            if attempt == 0:
                time.sleep(0.4)
                continue
            _record_sidecar_failure(symbol, exc)
            return None
        except Exception as exc:
            _record_sidecar_failure(symbol, exc)
            return None
    return None


async def infer_remote_async(
    symbol: str,
    df: pd.DataFrame,
    timeout: Optional[float] = None,
    force_refresh: bool = False,
) -> Optional[Dict[str, Any]]:
    """Asynchronous HTTP call to the ML Sidecar with wake retry and cooldown circuit breaker."""
    try:
        req = _build_infer_request(symbol, df, timeout, force_refresh=force_refresh)
    except Exception as exc:
        _record_sidecar_failure(symbol, exc)
        return None
    if req is None:
        return None
    endpoint, payload, headers, to = req

    client = _get_async_client(to)
    for attempt in range(2):
        try:
            resp = await client.post(endpoint, json=payload, headers=headers, timeout=to)
            parsed, should_retry = _parse_infer_response(symbol, resp)
            if parsed is not None or not should_retry:
                return parsed
            if attempt == 0:
                await asyncio.sleep(0.4)
                continue
            _record_sidecar_failure(symbol, RuntimeError(f"HTTP {resp.status_code}"))
            return None
        except httpx.ConnectError as exc:
            if attempt == 0:
                await asyncio.sleep(0.4)
                continue
            _record_sidecar_failure(symbol, exc)
            return None
        except Exception as exc:
            _record_sidecar_failure(symbol, exc)
            return None
    return None
