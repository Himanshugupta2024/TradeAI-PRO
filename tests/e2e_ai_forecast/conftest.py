"""Offline-deterministic E2E harness for `🔮 AI Forecast` (`tests/e2e_ai_forecast/`).

Provides:
  - Seeded deterministic synthetic OHLCV generators (`uptrend`, `downtrend`,
    `sideways`, `flash_crash`, `insufficient_bars`, `benchmark_and_vix`).
  - Complete autouse isolation of caches (`_PREDICTION_CACHE`, `_ENSEMBLE_PRED_CACHE`,
    `_INDICATOR_CACHE`, `nse_fetcher._cache`), ML singletons, `api.ml_client` state,
    `MODELS_DIR`, and environment variables.
  - Default network stubs for Yahoo, TradingView, Box C Shoonya feed, NSE clock,
    and Binance historical fetcher.
  - In-process Box B ASGI bridge (`mount_box_b_sidecar`) using `TestClient` /
    `httpx.MockTransport` without opening network sockets.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any, Callable, Dict, Optional
from unittest.mock import AsyncMock

import httpx
import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient


# ---------------------------------------------------------------------------
# Deterministic Synthetic OHLCV Generators (Fixed Seed = 42)
# ---------------------------------------------------------------------------

def _normalize_ohlcv(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    out["open"] = out["open"].astype(float)
    out["high"] = np.maximum(out["high"].astype(float), np.maximum(out["open"], out["close"]))
    out["low"] = np.minimum(out["low"].astype(float), np.minimum(out["open"], out["close"]))
    out["low"] = np.maximum(out["low"], 0.01)
    out["close"] = out["close"].astype(float)
    out["volume"] = np.maximum(out["volume"].astype(float), 0.0)
    return out


def make_uptrend_ohlcv(
    n: int = 260,
    start_price: float = 100.0,
    daily_drift: float = 0.004,
    noise_std: float = 0.004,
    seed: int = 42,
    end_date: str = "2026-01-30",
) -> pd.DataFrame:
    """Steady monotonic uptrend with realistic swing pivots and bullish EMA stack."""
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range(end=end_date, periods=n)
    t = np.arange(n, dtype=float)
    wave = 0.008 * np.sin(t * 2.0 * np.pi / 18.0)
    noise = rng.normal(0.0, noise_std, size=n)
    log_rets = daily_drift + wave * 0.15 + noise
    close = start_price * np.exp(np.cumsum(log_rets))
    open_p = np.roll(close, 1) * (1.0 + rng.normal(0.0, 0.0015, size=n))
    open_p[0] = start_price
    spread = np.abs(rng.normal(0.007, 0.002, size=n)) + 0.003
    high = np.maximum(open_p, close) * (1.0 + spread)
    low = np.minimum(open_p, close) * (1.0 - spread * 0.8)
    volume = rng.integers(900_000, 1_400_000, size=n).astype(float)
    volume[-1] = float(np.mean(volume[-21:-1]) * 1.45)
    df = pd.DataFrame(
        {
            "timestamp": dates,
            "open": open_p,
            "high": high,
            "low": low,
            "close": close,
            "volume": volume,
        },
        index=dates,
    )
    return _normalize_ohlcv(df)


def make_downtrend_ohlcv(
    n: int = 260,
    start_price: float = 400.0,
    daily_drift: float = -0.004,
    noise_std: float = 0.004,
    seed: int = 42,
    end_date: str = "2026-01-30",
) -> pd.DataFrame:
    """Steady downtrend with bearish EMA stack (close < EMA20 < EMA50 < EMA200)."""
    rng = np.random.default_rng(seed + 1)
    dates = pd.bdate_range(end=end_date, periods=n)
    t = np.arange(n, dtype=float)
    wave = 0.008 * np.sin(t * 2.0 * np.pi / 18.0)
    noise = rng.normal(0.0, noise_std, size=n)
    log_rets = daily_drift + wave * 0.15 + noise
    close = start_price * np.exp(np.cumsum(log_rets))
    open_p = np.roll(close, 1) * (1.0 + rng.normal(0.0, 0.0015, size=n))
    open_p[0] = start_price
    spread = np.abs(rng.normal(0.007, 0.002, size=n)) + 0.003
    high = np.maximum(open_p, close) * (1.0 + spread * 0.8)
    low = np.minimum(open_p, close) * (1.0 - spread)
    volume = rng.integers(900_000, 1_400_000, size=n).astype(float)
    volume[-1] = float(np.mean(volume[-21:-1]) * 1.40)
    df = pd.DataFrame(
        {
            "timestamp": dates,
            "open": open_p,
            "high": high,
            "low": low,
            "close": close,
            "volume": volume,
        },
        index=dates,
    )
    return _normalize_ohlcv(df)


def make_sideways_ohlcv(
    n: int = 260,
    center_price: float = 200.0,
    amplitude: float = 2.0,
    period: int = 20,
    seed: int = 42,
    end_date: str = "2026-01-30",
) -> pd.DataFrame:
    """Bounded range oscillation with low ADX and compressed ATR."""
    rng = np.random.default_rng(seed + 2)
    dates = pd.bdate_range(end=end_date, periods=n)
    t = np.arange(n, dtype=float)
    close = center_price + amplitude * np.sin(2.0 * np.pi * t / period) + rng.normal(0.0, 0.25, size=n)
    open_p = np.roll(close, 1)
    open_p[0] = center_price
    high = np.maximum(open_p, close) + 0.65
    low = np.minimum(open_p, close) - 0.65
    volume = rng.integers(500_000, 750_000, size=n).astype(float)
    df = pd.DataFrame(
        {
            "timestamp": dates,
            "open": open_p,
            "high": high,
            "low": low,
            "close": close,
            "volume": volume,
        },
        index=dates,
    )
    return _normalize_ohlcv(df)


def make_flash_crash_ohlcv(
    n: int = 260,
    base_price: float = 500.0,
    crash_pct: float = -0.18,
    volume_spike: float = 8.0,
    seed: int = 42,
    end_date: str = "2026-01-30",
) -> pd.DataFrame:
    """Normal history followed by an extreme final-bar flash crash (>4% gap, >5x ATR, >4 sigma vol)."""
    df = make_uptrend_ohlcv(
        n=n,
        start_price=base_price * 0.75,
        daily_drift=0.001,
        noise_std=0.003,
        seed=seed + 3,
        end_date=end_date,
    )
    prev_close = float(df["close"].iloc[-2])
    avg_vol = float(df["volume"].iloc[-21:-1].mean())
    crash_open = prev_close * 0.92  # -8% overnight gap
    crash_close = prev_close * (1.0 + crash_pct)  # -18% close drop
    crash_high = crash_open * 1.01
    crash_low = crash_close * 0.94

    idx = df.index[-1]
    df.loc[idx, "open"] = crash_open
    df.loc[idx, "close"] = crash_close
    df.loc[idx, "high"] = max(crash_high, crash_open, crash_close)
    df.loc[idx, "low"] = min(crash_low, crash_open, crash_close)
    df.loc[idx, "volume"] = avg_vol * volume_spike
    return _normalize_ohlcv(df)


def make_insufficient_ohlcv(
    n: int = 45,
    base_price: float = 150.0,
    seed: int = 42,
    end_date: str = "2026-01-30",
) -> pd.DataFrame:
    """Valid OHLCV DataFrame with strictly fewer than 60 bars (IPO scenario)."""
    return make_uptrend_ohlcv(
        n=n,
        start_price=base_price,
        daily_drift=0.002,
        noise_std=0.004,
        seed=seed + 4,
        end_date=end_date,
    )


def make_benchmark_and_vix(
    n: int = 260,
    nifty_trend: float = 0.0,
    vix_level: float = 14.5,
    seed: int = 42,
    end_date: str = "2026-01-30",
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Deterministic aligned `^NSEI` and `^INDIAVIX` DataFrames."""
    nifty_df = make_uptrend_ohlcv(
        n=n,
        start_price=22_000.0,
        daily_drift=nifty_trend,
        noise_std=0.002,
        seed=seed + 5,
        end_date=end_date,
    )
    rng = np.random.default_rng(seed + 6)
    dates = pd.bdate_range(end=end_date, periods=n)
    vix_close = np.full(n, float(vix_level)) + rng.normal(0.0, 0.15, size=n)
    vix_close[-1] = float(vix_level)
    vix_close = np.maximum(vix_close, 8.0)
    vix_df = pd.DataFrame(
        {
            "timestamp": dates,
            "open": vix_close,
            "high": vix_close + 0.3,
            "low": np.maximum(vix_close - 0.3, 7.5),
            "close": vix_close,
            "volume": np.zeros(n, dtype=float),
        },
        index=dates,
    )
    return nifty_df, _normalize_ohlcv(vix_df)


# ---------------------------------------------------------------------------
# Autouse Isolation & Offline Network Stubs
# ---------------------------------------------------------------------------

def _clear_all_ai_caches_and_singletons() -> None:
    mods = sys.modules

    pe = mods.get("agents.ai_engine.prediction_engine")
    if pe is not None and hasattr(pe, "_PREDICTION_CACHE"):
        pe._PREDICTION_CACHE.clear()

    ens = mods.get("agents.ai_engine.ensemble")
    if ens is not None:
        if hasattr(ens, "_ENSEMBLE_PRED_CACHE"):
            ens._ENSEMBLE_PRED_CACHE.clear()
        if hasattr(ens, "_last_effective_weights"):
            ens._last_effective_weights = None

    ind = mods.get("agents.feature_engine.indicators")
    if ind is not None and hasattr(ind, "_INDICATOR_CACHE"):
        ind._INDICATOR_CACHE.clear()

    nse_f = mods.get("agents.market_intelligence.nse_fetcher")
    if nse_f is not None and hasattr(nse_f, "_cache"):
        nse_f._cache.clear()

    xgb = mods.get("agents.ai_engine.xgboost_model")
    if xgb is not None and hasattr(xgb, "_predictor"):
        xgb._predictor = None

    lgbm = mods.get("agents.ai_engine.lightgbm_model")
    if lgbm is not None and hasattr(lgbm, "_predictor"):
        lgbm._predictor = None

    logit = mods.get("agents.ai_engine.logistic_baseline")
    if logit is not None and hasattr(logit, "_predictor"):
        logit._predictor = None

    meta = mods.get("agents.ai_engine.meta_learner")
    if meta is not None and hasattr(meta, "_META_LEARNER"):
        meta._META_LEARNER = None

    calib = mods.get("agents.ai_engine.calibrator")
    if calib is not None and hasattr(calib, "_CALIBRATOR"):
        calib._CALIBRATOR = None

    anom = mods.get("agents.ai_engine.anomaly_detector")
    if anom is not None and hasattr(anom, "_ANOMALY_DETECTOR"):
        anom._ANOMALY_DETECTOR = None

    reg = mods.get("agents.ai_engine.model_registry")
    if reg is not None and hasattr(reg, "_REGISTRY"):
        reg._REGISTRY = None

    ml_c = mods.get("api.ml_client")
    if ml_c is not None:
        if hasattr(ml_c, "reset_ml_sidecar_state"):
            ml_c.reset_ml_sidecar_state()
        if getattr(ml_c, "_sync_client", None) is not None:
            try:
                ml_c._sync_client.close()
            except Exception:
                pass
            ml_c._sync_client = None
        if getattr(ml_c, "_async_client", None) is not None:
            ml_c._async_client = None


def _purge_ai_runtime_state() -> None:
    try:
        from db.connection import SessionLocal
        from db.models import RuntimeState

        session = SessionLocal()
        try:
            session.query(RuntimeState).filter(
                RuntimeState.state_key.in_(["model_bundle:v1"])
                | RuntimeState.state_key.like("ai_forecast%")
                | RuntimeState.state_key.like("prediction%")
                | RuntimeState.state_key.like("validation_metrics%")
            ).delete(synchronize_session=False)
            session.commit()
        finally:
            session.close()
    except Exception:
        pass


@pytest.fixture
def market_feed_registry() -> Dict[str, pd.DataFrame]:
    """Mutable symbol -> OHLCV DataFrame registry served by offline provider stubs."""
    nifty_df, vix_df = make_benchmark_and_vix()
    return {
        "^NSEI": nifty_df,
        "^INDIAVIX": vix_df,
    }


@pytest.fixture(autouse=True)
def isolate_ai_forecast_e2e(monkeypatch, market_feed_registry):
    """Strict per-test cache, singleton, env var, and outbound network isolation."""
    from config import settings

    tracked_env = (
        "ML_SIDECAR_URL",
        "ML_INTERNAL_TOKEN",
        "ML_SIDECAR_TIMEOUT_SEC",
        "ML_SIDECAR_COOLDOWN_SEC",
        "ML_SIDECAR_FAILURES_TO_TRIP",
        "FEED_SERVICE_URL",
        "FEED_INTERNAL_TOKEN",
        "ENABLE_PYTORCH_MODELS",
        "SERVICE_ROLE",
        "MODELS_DIR",
        "LIGHTWEIGHT_API_MODE",
        "ADMIN_API_KEY",
        "CYCLE_SCHEDULER_ENABLED",
        "EOD_REVIEW_SCHEDULER_ENABLED",
        "SELF_PING_ENABLED",
    )
    saved_env = {k: os.environ.get(k) for k in tracked_env}
    saved_lightweight_attr = getattr(settings, "LIGHTWEIGHT_API_MODE", True)

    _clear_all_ai_caches_and_singletons()
    _purge_ai_runtime_state()

    # Safe deterministic env defaults
    monkeypatch.setenv("ML_SIDECAR_URL", "")
    monkeypatch.setenv("ML_INTERNAL_TOKEN", "")
    monkeypatch.setenv("FEED_SERVICE_URL", "")
    monkeypatch.setenv("ENABLE_PYTORCH_MODELS", "false")
    monkeypatch.setenv("SERVICE_ROLE", "api")
    monkeypatch.setenv("CYCLE_SCHEDULER_ENABLED", "false")
    monkeypatch.setenv("EOD_REVIEW_SCHEDULER_ENABLED", "false")
    monkeypatch.setenv("SELF_PING_ENABLED", "false")

    # Sync api.ml_client module-level env cache variables
    import api.ml_client as ml_client

    monkeypatch.setattr(ml_client, "ML_SIDECAR_URL", "")
    monkeypatch.setattr(ml_client, "ML_INTERNAL_TOKEN", "")
    monkeypatch.setattr(ml_client, "ML_SIDECAR_FAILURES_TO_TRIP", 2)
    monkeypatch.setattr(ml_client, "ML_SIDECAR_COOLDOWN_SEC", 60.0)

    # Stub all external network & clock boundaries
    from data.providers.yahoo import YahooProvider
    from data.providers.tradingview import TradingViewProvider
    import agents.market_intelligence.nse_fetcher as nse_fetcher
    import agents.data_ingestion.nse_live_quote as nse_live_quote
    import api.feed_client as feed_client

    async def _stub_get_batch_ohlcv(self, symbols, period="1y", interval="1d"):
        out: Dict[str, pd.DataFrame] = {}
        for sym in symbols:
            clean = sym.replace(".NS", "").replace(".BO", "")
            if sym in market_feed_registry:
                out[sym] = market_feed_registry[sym].copy()
            elif clean in market_feed_registry:
                out[sym] = market_feed_registry[clean].copy()
        return out

    def _stub_fetch_arbitrary(symbol: str, period: str = "1y", interval: str = "1d"):
        clean = (symbol or "").replace(".NS", "").replace(".BO", "")
        if symbol in market_feed_registry:
            return market_feed_registry[symbol].copy()
        if clean in market_feed_registry:
            return market_feed_registry[clean].copy()
        return None

    monkeypatch.setattr(YahooProvider, "get_batch_ohlcv", _stub_get_batch_ohlcv)
    monkeypatch.setattr(nse_fetcher, "fetch_arbitrary_symbol", _stub_fetch_arbitrary)
    monkeypatch.setattr(nse_fetcher, "fetch_ohlcv", lambda symbol, *a, **kw: _stub_fetch_arbitrary(symbol))
    monkeypatch.setattr(TradingViewProvider, "get_quote", AsyncMock(return_value=None))
    monkeypatch.setattr(feed_client, "fetch_feed_snapshot", AsyncMock(return_value=None))
    monkeypatch.setattr(nse_live_quote, "is_nse_market_open", lambda: False)

    yield

    _clear_all_ai_caches_and_singletons()
    _purge_ai_runtime_state()
    for k, v in saved_env.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    settings.LIGHTWEIGHT_API_MODE = saved_lightweight_attr


# ---------------------------------------------------------------------------
# Reusable Fixtures: Models Dir Isolation, Dual-Mode API Client & Box B Bridge
# ---------------------------------------------------------------------------

@pytest.fixture
def isolated_models_dir(tmp_path: Path, monkeypatch) -> Path:
    """Isolate `MODELS_DIR` and predictor file paths to a temporary directory."""
    mdir = tmp_path / "models"
    mdir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("MODELS_DIR", str(mdir))

    import agents.ai_engine.xgboost_model as xgb_mod
    import agents.ai_engine.lightgbm_model as lgbm_mod
    import agents.ai_engine.meta_learner as meta_mod
    import agents.ai_engine.calibrator as cal_mod
    import agents.ai_engine.logistic_baseline as log_mod
    import agents.ai_engine.anomaly_detector as anom_mod

    monkeypatch.setattr(xgb_mod, "DEFAULT_MODEL_PATH", str(mdir / "xgb_model.pkl"), raising=False)
    monkeypatch.setattr(lgbm_mod, "DEFAULT_MODEL_PATH", str(mdir / "lgbm_model.pkl"), raising=False)
    monkeypatch.setattr(meta_mod, "DEFAULT_META_MODEL_PATH", str(mdir / "meta_learner.pkl"))
    monkeypatch.setattr(cal_mod, "DEFAULT_CALIBRATOR_PATH", str(mdir / "calibrator.pkl"))
    monkeypatch.setattr(log_mod, "DEFAULT_LOGISTIC_MODEL_PATH", str(mdir / "logistic_model.pkl"))
    monkeypatch.setattr(log_mod, "DEFAULT_LOGISTIC_SCALER_PATH", str(mdir / "logistic_scaler.pkl"))
    monkeypatch.setattr(anom_mod, "DEFAULT_MODEL_PATH", str(mdir / "anomaly_detector.pkl"))

    # Redirect get_* singletons inside tmp_path so ensemble.py never loads repo models/
    xgb_mod._predictor = None
    lgbm_mod._predictor = None
    log_mod._predictor = None
    meta_mod._META_LEARNER = None
    cal_mod._CALIBRATOR = None
    anom_mod._ANOMALY_DETECTOR = None

    monkeypatch.setattr(
        xgb_mod,
        "get_xgb_predictor",
        lambda model_path=None: xgb_mod.XGBoostPredictor(model_path=str(model_path or (mdir / "xgb_model.pkl"))),
    )
    monkeypatch.setattr(
        lgbm_mod,
        "get_lgbm_predictor",
        lambda model_path=None: lgbm_mod.LightGBMPredictor(model_path=str(model_path or (mdir / "lgbm_model.pkl"))),
    )

    def _get_temp_meta():
        if meta_mod._META_LEARNER is None:
            meta_mod._META_LEARNER = meta_mod.MetaStackingLearner(model_path=str(mdir / "meta_learner.pkl"))
        return meta_mod._META_LEARNER

    def _get_temp_cal():
        if cal_mod._CALIBRATOR is None:
            cal_mod._CALIBRATOR = cal_mod.ProbabilityCalibrator(model_path=str(mdir / "calibrator.pkl"))
        return cal_mod._CALIBRATOR

    def _get_temp_log():
        if log_mod._predictor is None:
            log_mod._predictor = log_mod.LogisticBaselinePredictor(
                model_path=str(mdir / "logistic_model.pkl"),
                scaler_path=str(mdir / "logistic_scaler.pkl"),
            )
        return log_mod._predictor

    def _get_temp_anom():
        if anom_mod._ANOMALY_DETECTOR is None:
            anom_mod._ANOMALY_DETECTOR = anom_mod.MarketAnomalyDetector(model_path=str(mdir / "anomaly_detector.pkl"))
        return anom_mod._ANOMALY_DETECTOR

    monkeypatch.setattr(meta_mod, "get_meta_learner", _get_temp_meta)
    monkeypatch.setattr(cal_mod, "get_calibrator", _get_temp_cal)
    monkeypatch.setattr(log_mod, "get_logistic_predictor", _get_temp_log)
    monkeypatch.setattr(anom_mod, "get_anomaly_detector", _get_temp_anom)
    return mdir


@pytest.fixture
def api_client_factory(monkeypatch):
    """Factory returning FastAPI `TestClient(server.app)` in lightweight or full mode."""
    from config import settings
    from server import app

    def _make(lightweight: bool = True) -> TestClient:
        monkeypatch.setenv("LIGHTWEIGHT_API_MODE", "true" if lightweight else "false")
        monkeypatch.setattr(settings, "LIGHTWEIGHT_API_MODE", lightweight, raising=False)
        return TestClient(app, raise_server_exceptions=False)

    return _make


@pytest.fixture
def box_b_client():
    """In-process TestClient for Box B `ml_server.app`."""
    import ml_server

    return TestClient(ml_server.app, raise_server_exceptions=False)


@pytest.fixture
def mount_box_b_sidecar(monkeypatch):
    """Wire Box A `api.ml_client` to an in-process Box B ASGI app or custom HTTP handler."""
    import api.ml_client as ml_client

    def _mount(
        *,
        token: str = "e2e-sidecar-secret",
        handler: Optional[Callable[[httpx.Request], httpx.Response]] = None,
        use_real_ml_server: bool = False,
    ) -> str:
        url = "http://ml-sidecar.test"
        monkeypatch.setenv("ML_SIDECAR_URL", url)
        monkeypatch.setenv("ML_INTERNAL_TOKEN", token)
        monkeypatch.setattr(ml_client, "ML_SIDECAR_URL", url)
        monkeypatch.setattr(ml_client, "ML_INTERNAL_TOKEN", token)
        ml_client.reset_ml_sidecar_state()

        if use_real_ml_server:
            import ml_server

            async def _box_b_isolated_asgi(scope, receive, send):
                prev_role = os.environ.get("SERVICE_ROLE")
                prev_url = os.environ.get("ML_SIDECAR_URL")
                prev_lw = os.environ.get("LIGHTWEIGHT_API_MODE")
                os.environ["SERVICE_ROLE"] = "ml_sidecar"
                os.environ["ML_SIDECAR_URL"] = ""
                os.environ["LIGHTWEIGHT_API_MODE"] = "false"
                try:
                    await ml_server.app(scope, receive, send)
                finally:
                    if prev_role is None:
                        os.environ.pop("SERVICE_ROLE", None)
                    else:
                        os.environ["SERVICE_ROLE"] = prev_role
                    if prev_url is None:
                        os.environ.pop("ML_SIDECAR_URL", None)
                    else:
                        os.environ["ML_SIDECAR_URL"] = prev_url
                    if prev_lw is None:
                        os.environ.pop("LIGHTWEIGHT_API_MODE", None)
                    else:
                        os.environ["LIGHTWEIGHT_API_MODE"] = prev_lw

            client = TestClient(_box_b_isolated_asgi, base_url=url, raise_server_exceptions=False)
        elif handler is not None:
            transport = httpx.MockTransport(handler)
            client = httpx.Client(transport=transport, timeout=5.0)
        else:
            raise ValueError("Specify either use_real_ml_server=True or handler=...")

        monkeypatch.setattr(ml_client, "_sync_client", client)
        return url

    return _mount


def fit_minimal_tabular_stack(models_dir: Path, df: pd.DataFrame) -> Dict[str, Any]:
    """Train minimal non-degenerate XGB/LGBM/Logit/Meta/Calibrator artifacts into `models_dir`."""
    import json
    import pickle
    from sklearn.linear_model import LogisticRegression
    from agents.ai_engine.xgboost_model import (
        XGBoostPredictor,
        FEATURE_COLS_XGB_BASE,
        FEATURE_COLS_XGB_ADVANCED,
    )
    from agents.ai_engine.lightgbm_model import LightGBMPredictor
    from agents.ai_engine.logistic_baseline import LogisticBaselinePredictor
    from agents.ai_engine.meta_learner import MetaStackingLearner, META_FEATURE_NAMES
    from agents.ai_engine.calibrator import ProbabilityCalibrator
    from agents.feature_engine.indicators import calculate_indicators

    enriched = calculate_indicators(df.copy())
    cols_45 = FEATURE_COLS_XGB_BASE + FEATURE_COLS_XGB_ADVANCED

    rng = np.random.default_rng(42)
    n_rows = 160
    X_syn = rng.normal(0.0, 1.0, size=(n_rows, len(cols_45)))
    y_syn = (X_syn[:, 0] + 0.8 * X_syn[:, 1] > 0.0).astype(int)

    base_clf_xgb = LogisticRegression(max_iter=300, random_state=42)
    base_clf_xgb.fit(X_syn, y_syn)
    xgb_path = models_dir / "xgb_model.pkl"
    with open(xgb_path, "wb") as f:
        pickle.dump(
            {
                "model": base_clf_xgb,
                "feature_importance": {},
                "feature_cols": cols_45,
                "feature_set_version": "scale_free_v2",
            },
            f,
        )
    xgb = XGBoostPredictor(model_path=str(xgb_path))

    base_clf_lgbm = LogisticRegression(max_iter=300, random_state=43)
    base_clf_lgbm.fit(X_syn, y_syn)
    lgbm_path = models_dir / "lgbm_model.pkl"
    with open(lgbm_path, "wb") as f:
        pickle.dump(
            {
                "model": base_clf_lgbm,
                "feature_importance": {},
                "feature_cols": cols_45,
                "feature_set_version": "scale_free_v2",
            },
            f,
        )
    lgbm = LightGBMPredictor(model_path=str(lgbm_path))

    y_logit = (enriched["close"].pct_change().shift(-1).fillna(0.0) > 0.0).astype(int)
    if y_logit.nunique() < 2:
        y_logit.iloc[: len(y_logit) // 2] = 0
        y_logit.iloc[len(y_logit) // 2 :] = 1
    logit = LogisticBaselinePredictor(
        model_path=str(models_dir / "logistic_model.pkl"),
        scaler_path=str(models_dir / "logistic_scaler.pkl"),
    )
    logit.fit(enriched, y_logit, save=True)

    X_meta = pd.DataFrame(rng.uniform(0.1, 0.9, size=(120, len(META_FEATURE_NAMES))), columns=META_FEATURE_NAMES)
    y_meta = ((X_meta["xgb_prob"] + X_meta["lgbm_prob"] + X_meta["logit_prob"]) / 3.0 > 0.5).astype(int)
    meta = MetaStackingLearner(model_path=str(models_dir / "meta_learner.pkl"))
    meta.fit(X_meta, y_meta, save=True)

    cal = ProbabilityCalibrator(model_path=str(models_dir / "calibrator.pkl"))
    cal.fit_calibration(meta._model, X_meta, y_meta, save=True)

    meta_json = {
        "feature_set_version": "scale_free_v2",
        "trained_symbols": ["SYN_UP", "SYN_DOWN"],
    }
    (models_dir / "model_meta.json").write_text(json.dumps(meta_json), encoding="utf-8")
    return {
        "xgb": xgb,
        "lgbm": lgbm,
        "logit": logit,
        "meta": meta,
        "cal": cal,
    }
