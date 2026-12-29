"""FastAPI application factory with structured background task lifecycle management."""

from __future__ import annotations



import asyncio

import logging

import os

import sys

import time

import warnings



# Suppress known 3rd-party deprecation warnings (e.g. yfinance with pandas 3.x / Pandas4Warning) in production

warnings.filterwarnings("ignore", module=r"yfinance(\..*)?")

warnings.filterwarnings("ignore", message=r".*The inplace keyword.*")

warnings.filterwarnings("ignore", message=r".*mode\.copy_on_write.*")

warnings.filterwarnings("ignore", message=r".*Timestamp\.utcnow is deprecated.*")

warnings.filterwarnings("ignore", message=r".*If you are loading a serialized model.*", category=UserWarning, module=r"xgboost.*")

try:

    import pandas.errors as _pde

    for _w_name in ("Pandas4Warning", "PandasDeprecationWarning", "PandasChangeWarning", "PandasFutureWarning"):

        if hasattr(_pde, _w_name):

            warnings.filterwarnings("ignore", category=getattr(_pde, _w_name))

except Exception:

    pass



import httpx

from fastapi import FastAPI

from fastapi.middleware.cors import CORSMiddleware

from fastapi.staticfiles import StaticFiles



from config import settings

from db.connection import init_db



from api.paths import STATIC_DIR

from api import service as svc

from api.routes import router



logger = logging.getLogger(__name__)



# Self-ping interval: every 10 minutes to prevent Render free-tier spin-down.

_KEEP_ALIVE_INTERVAL = 600



# Retain strong references to background tasks to prevent premature garbage collection

# and to support clean cancellation and graceful shutdown.

_background_tasks: set[asyncio.Task] = set()





def _env_flag(name: str, default: bool) -> bool:

    raw = os.environ.get(name)

    if raw is None:

        if ("pytest" in sys.modules or os.environ.get("PYTEST_CURRENT_TEST")) and name in (

            "INITIAL_LOAD_ENABLED",

            "BACKGROUND_REFRESH_ENABLED",

            "SWING_OUTCOME_TASK_ENABLED",

        ):

            return False

        return default

    return raw.strip().lower() in {"1", "true", "yes", "on"}





def _spawn_task(coro, name: str) -> asyncio.Task:

    task = asyncio.create_task(coro, name=name)

    _background_tasks.add(task)

    task.add_done_callback(_background_tasks.discard)

    return task





def _in_sidecar_warm_window(now_utc=None) -> bool:
    """Match Cloudflare Worker shouldPingSidecars(): 08:30-16:30 IST Mon-Fri unless disabled."""
    if os.environ.get("SIDECAR_MARKET_HOURS_ONLY", "true").strip().lower() in ("false", "0", "no", "off"):
        return True
    from datetime import datetime, timedelta, timezone

    ist = timezone(timedelta(hours=5, minutes=30))
    now_ist = (now_utc or datetime.now(timezone.utc)).astimezone(ist)
    if now_ist.weekday() >= 5:
        return False
    mins = now_ist.hour * 60 + now_ist.minute
    return 8 * 60 + 30 <= mins < 16 * 60 + 30


async def _keep_alive_task():
    """Periodically ping public URL (and ML sidecar during market hours) to prevent Render spin-down."""
    public_url = os.environ.get("RENDER_EXTERNAL_URL") or "https://trading-api-n1wt.onrender.com"
    url = f"{public_url.rstrip('/')}/api/health/live"
    ml_url = os.environ.get("ML_SIDECAR_URL", "").rstrip("/")
    ml_health_url = f"{ml_url}/health/live" if ml_url else None

    try:
        await asyncio.sleep(30)  # Wait for startup to settle before first ping
        while True:
            try:
                async with httpx.AsyncClient(timeout=10) as client:
                    await client.get(url)
                    if ml_health_url and _in_sidecar_warm_window():
                        await client.get(ml_health_url)
            except Exception as exc:
                logger.debug("Keep-alive ping failed (non-critical): %s", exc)

            await asyncio.sleep(_KEEP_ALIVE_INTERVAL)
    except asyncio.CancelledError:
        logger.debug("Keep-alive ping task cancelled.")


async def _paper_alert_monitor_task():
    """
    Lightweight 60s loop evaluating open tracked paper alerts across completed bars.
    Zero outbound HTTP calls when 0 alerts are open; fires Telegram Entry/SL/TP/BE hooks.
    """
    try:
        interval_sec = max(30, int(os.environ.get("PAPER_ALERT_CHECK_INTERVAL_SEC", "60")))
    except ValueError:
        interval_sec = 60

    svc.logger.info("paper_alert_monitor started (interval=%ss, paper-only)", interval_sec)
    try:
        await asyncio.sleep(45)  # Let boot hydration settle first
        while True:
            try:
                from agents.execution.signal_lifecycle import check_all_open_paper_alerts

                res = await asyncio.wait_for(
                    asyncio.to_thread(check_all_open_paper_alerts, 25),
                    timeout=35.0,
                )
                if isinstance(res, dict) and (res.get("transitioned") or 0) > 0:
                    svc.logger.info(
                        "paper_alert_monitor transitioned %d/%d open alert(s)",
                        int(res.get("transitioned") or 0),
                        int(res.get("open_count") or 0),
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                svc.logger.debug("paper_alert_monitor tick error (non-fatal): %s", exc)
            await asyncio.sleep(interval_sec)
    except asyncio.CancelledError:
        svc.logger.debug("paper_alert_monitor task cancelled.")





def _lifespan_context():

    from contextlib import asynccontextmanager

    from agents.stock_screener import start_morning_scan_task, start_screener_task



    @asynccontextmanager
    async def lifespan(app: FastAPI):
        svc._SERVER_START_TIME = time.time()
        is_lightweight = _env_flag("LIGHTWEIGHT_API_MODE", False)

        # Project persisted operator knob overrides onto the settings module at
        # boot. Live knobs already resolve per-decision; this covers the call
        # sites that still read `settings.X` directly.
        try:
            from agents.execution.runtime_controls import apply_overrides_to_settings

            applied = await asyncio.wait_for(asyncio.to_thread(apply_overrides_to_settings), timeout=2.0)
            if applied:
                svc.logger.info("Operator runtime overrides applied at boot: %s", ", ".join(applied))
        except Exception as rc_exc:
            svc.logger.warning("Runtime override boot application skipped: %s", rc_exc)

        # Run DB hydration and model warmup in a non-blocking background task so
        # Uvicorn binds the port immediately (<0.1s). This prevents Render free-tier
        # edge routers from timing out with 'hibernate-wake-error (503)'.
        async def _async_warmup_and_hydrate():
            try:
                await asyncio.wait_for(asyncio.to_thread(init_db), timeout=5.0)
            except Exception as exc:
                svc.logger.warning("Database schema initialization warning (non-fatal): %s", exc)

            nse_boot_on = True
            try:
                from agents.execution.market_control import get_market_focus_state, is_market_enabled

                boot_focus = await asyncio.wait_for(asyncio.to_thread(get_market_focus_state), timeout=2.0)
                nse_boot_on = is_market_enabled("NSE", boot_focus)
            except Exception as fc_exc:
                svc.logger.debug("Boot market focus check failed (defaulting NSE ON): %s", fc_exc)
                nse_boot_on = True

            if nse_boot_on:
                try:
                    from db.runtime_state import get_runtime_state
                    from agents.market_intelligence.market_data import restore_tradeflow_cache
                    snapshot = await asyncio.to_thread(get_runtime_state, "tradeflow_snapshot:v1")
                    if restore_tradeflow_cache(snapshot):
                        svc.logger.info("Restored persisted NSE institutional flow cache on startup.")
                except Exception as exc:
                    svc.logger.debug("Tradeflow startup restoration skipped: %s", exc)

                try:
                    await svc._hydrate_swing_cache_from_db()
                except Exception as exc:
                    svc.logger.warning("Swing cache hydration raised on startup: %s", exc)

                try:
                    await svc._hydrate_signals_cache_from_db()
                except Exception as exc:
                    svc.logger.warning("Signals cache hydration raised on startup: %s", exc)

                try:
                    from agents.ai_engine.prediction_engine import hydrate_prediction_cache_from_db
                    await asyncio.wait_for(asyncio.to_thread(hydrate_prediction_cache_from_db), timeout=3.0)
                except Exception as exc:
                    svc.logger.debug("Prediction cache startup hydration skipped: %s", exc)

                try:
                    await svc._hydrate_context_v3_from_db()
                    if svc._derivatives_context.get("status") != "ok":
                        from agents.data_ingestion.derivatives_oi import get_derivatives_intelligence
                        oi = await asyncio.wait_for(get_derivatives_intelligence("NIFTY"), timeout=5.0)
                        if isinstance(oi, dict) and oi.get("status") == "ok":
                            svc._derivatives_context.clear()
                            svc._derivatives_context.update(oi)
                except Exception as exc:
                    svc.logger.debug("Data Brain V3 startup context hydration skipped: %s", exc)

                try:
                    from agents.market_intelligence.watchlist_analyzer import hydrate_watchlist_cache_from_db
                    hydrated_wl = await asyncio.to_thread(hydrate_watchlist_cache_from_db)
                    if hydrated_wl > 0:
                        svc.logger.info("Restored %d watchlist EOD quotes from Supabase on startup.", hydrated_wl)
                except Exception as exc:
                    svc.logger.debug("Watchlist EOD startup restoration skipped: %s", exc)
            else:
                svc.logger.info(
                    "NSE disabled in Admin -> skipping NSE cache hydration (tradeflow, swing, signals, prediction, OI, watchlist) to save RAM."
                )

            try:
                from agents.analytics.feedback_loop import backfill_missing_paper_trades

                def _check_and_backfill():
                    res = backfill_missing_paper_trades()
                    if (
                        res.get("genuine_forward", 0) > 0
                        or res.get("legacy_incomplete", 0) > 0
                        or res.get("missing_trades_count", 0) > 0
                    ):
                        svc.logger.info("Auto-backfilled missing paper trade outcomes on startup: %s", res)
                await asyncio.to_thread(_check_and_backfill)
            except Exception as bf_err:
                svc.logger.debug("Paper trade outcomes startup backfill skipped: %s", bf_err)

            is_lightweight = _env_flag("LIGHTWEIGHT_API_MODE", False)
            if not nse_boot_on:
                svc.logger.info("NSE disabled in Admin -> skipping ModelRegistry warmup to save RAM.")
            elif not is_lightweight:
                try:
                    from agents.ai_engine.model_registry import get_model_registry
                    await asyncio.to_thread(get_model_registry().warmup_all)
                    svc._force_free_memory()
                except Exception as exc:
                    svc.logger.warning("ModelRegistry warmup raised on startup: %s", exc)
            else:
                svc.logger.info("LIGHTWEIGHT_API_MODE=true -> skipping ML model warmup to preserve RAM.")

            if not nse_boot_on:
                svc._loading_status = {"phase": "nse_disabled", "loaded": 0, "total": 0, "ready": True}
            elif not _env_flag("INITIAL_LOAD_ENABLED", True):
                svc._loading_status["ready"] = True
                svc._loading_status["phase"] = "ready_on_demand"
                svc.logger.info("Service initialized in on-demand mode. Readiness probe READY.")

        _spawn_task(_async_warmup_and_hydrate(), name="warmup_and_hydrate")
        _spawn_task(svc.broadcaster.broadcast_loop(), name="snapshot_broadcaster")
        # Enforce stops on bars that arrived while the process was down. Runs
        # regardless of INITIAL_LOAD_ENABLED: a restart must never leave a
        # position sitting past its stop.
        _spawn_task(svc._reconcile_open_positions_on_startup(), name="startup_reconcile")



        svc.logger.info("Starting server — market data will load in background...")

        boot_nse_enabled = True
        try:
            from agents.execution.market_control import is_market_enabled

            boot_nse_enabled = is_market_enabled("NSE")
        except Exception:
            boot_nse_enabled = True

        if not boot_nse_enabled:
            svc._loading_status = {"phase": "nse_disabled", "loaded": 0, "total": 0, "ready": True}
            svc.logger.info("NSE disabled in Admin -> skipping initial_load task to save RAM.")
        elif _env_flag("INITIAL_LOAD_ENABLED", True):
            _spawn_task(svc._initial_load(), name="initial_load")
        else:
            svc.logger.info("INITIAL_LOAD_ENABLED=false -> skipping initial data warm-up task")



        background_refresh_enabled = _env_flag("BACKGROUND_REFRESH_ENABLED", True)

        if background_refresh_enabled:

            _spawn_task(svc._background_refresh(), name="background_refresh")

        else:

            svc.logger.info("BACKGROUND_REFRESH_ENABLED=false -> skipping periodic background refresh")



        outcome_task_enabled = _env_flag("SWING_OUTCOME_TASK_ENABLED", True) and bool(

            getattr(settings, "SWING_OUTCOME_EVAL_ENABLED", True)

        )

        if background_refresh_enabled and outcome_task_enabled:

            _spawn_task(svc._swing_outcome_background(), name="swing_outcome_background")

        else:

            svc.logger.info(

                "Swing outcome task disabled (background=%s, outcome_enabled=%s)",

                background_refresh_enabled,

                outcome_task_enabled,

            )



        if _env_flag("SCREENER_TASK_ENABLED", False):

            _spawn_task(start_screener_task(), name="stock_screener_task")

        else:

            svc.logger.info("SCREENER_TASK_ENABLED=false -> skipping stock screener loop")



        if _env_flag("MORNING_SCAN_TASK_ENABLED", False):

            _spawn_task(start_morning_scan_task(), name="morning_scan_task")

        else:

            svc.logger.info("MORNING_SCAN_TASK_ENABLED=false -> skipping morning scan scheduler")



        if not is_lightweight and _env_flag("NIGHTLY_SCAN_ENABLED", False):
            _spawn_task(svc._nightly_swing_scan_background(), name="nightly_swing_scan")
        else:
            svc.logger.info("NIGHTLY_SCAN_ENABLED=false (or lightweight mode) -> skipping nightly SwingSpectrum scan")



        if _env_flag("SELF_PING_ENABLED", False):

            _spawn_task(_keep_alive_task(), name="keep_alive_task")

        else:

            svc.logger.info("SELF_PING_ENABLED=false -> skipping self-ping keep-alive task")

        async def _warm_bar_probe():
            try:
                from agents.execution.market_control import is_market_enabled
                if not await asyncio.to_thread(is_market_enabled, "NSE"):
                    svc.logger.info("NSE disabled in Admin -> skipping NIFTY 50 warm bar probe.")
                    return

                from db.runtime_state import get_runtime_state, set_runtime_state
                from api.data_honesty import IST
                from datetime import datetime, timezone

                # In lightweight mode, check Box C or recent persisted bar probe before scraping Yahoo
                if is_lightweight:
                    existing_probe = await asyncio.to_thread(get_runtime_state, "last_bar_probe:v1")
                    if isinstance(existing_probe, dict) and existing_probe.get("last_bar_at"):
                        try:
                            dt_existing = datetime.fromisoformat(str(existing_probe["last_bar_at"]).replace("Z", "+00:00"))
                            if (datetime.now(timezone.utc) - dt_existing.astimezone(timezone.utc)).total_seconds() < 1800:
                                return
                        except Exception:
                            pass

                    from api.feed_client import fetch_feed_snapshot, is_feed_configured
                    if is_feed_configured():
                        snap = await fetch_feed_snapshot(["NIFTY 50"])
                        bars = (snap or {}).get("bars", {}).get("NIFTY 50") if isinstance(snap, dict) else None
                        if bars:
                            last_t = bars[-1].get("t")
                            if last_t:
                                ts_dt = datetime.fromisoformat(str(last_t).replace("Z", "+00:00"))
                                if ts_dt.tzinfo is None:
                                    ts_dt = ts_dt.replace(tzinfo=IST)
                                await asyncio.to_thread(set_runtime_state, "last_bar_probe:v1", {
                                    "last_bar_at": ts_dt.isoformat(),
                                    "symbol": "NIFTY 50",
                                    "interval": "5m",
                                    "written_at": datetime.now(timezone.utc).isoformat(),
                                })
                                svc.logger.info("Warm bar probe recorded from Box C last_bar_at: %s", ts_dt.isoformat())
                                return

                from agents.market_intelligence.nse_fetcher import fetch_ohlcv
                df = await asyncio.to_thread(fetch_ohlcv, "NIFTY 50", "1d", "5m")
                if df is not None and not df.empty:
                    last_bar = df.iloc[-1]
                    ts = last_bar.get("timestamp") if "timestamp" in last_bar else None
                    if ts is None and hasattr(df, "index") and len(df.index) > 0:
                        ts = df.index[-1]
                    if ts is not None:
                        if isinstance(ts, str):
                            ts_dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                        elif hasattr(ts, "to_pydatetime"):
                            ts_dt = ts.to_pydatetime()
                        elif isinstance(ts, datetime):
                            ts_dt = ts
                        else:
                            ts_dt = None
                        if ts_dt is not None:
                            if ts_dt.tzinfo is None:
                                ts_dt = ts_dt.replace(tzinfo=IST)
                            await asyncio.to_thread(set_runtime_state, "last_bar_probe:v1", {
                                "last_bar_at": ts_dt.isoformat(),
                                "symbol": "NIFTY 50",
                                "interval": "5m",
                                "written_at": datetime.now(timezone.utc).isoformat(),
                            })
                            svc.logger.info("Warm bar probe recorded last_bar_at: %s", ts_dt.isoformat())
            except Exception as e:
                svc.logger.debug("Warm bar probe non-blocking failure: %s", e)

        _spawn_task(_warm_bar_probe(), name="warm_bar_probe")
        if not is_lightweight and _env_flag("INITIAL_LOAD_ENABLED", True) and hasattr(svc, "warmup_priority_quotes"):
            _spawn_task(svc.warmup_priority_quotes(), name="warmup_priority_quotes")

        # Event-loop lag + non-GC RSS history sampler (single lightweight coroutine).
        from utils.event_loop_monitor import run_event_loop_monitor
        _spawn_task(run_event_loop_monitor(), name="event_loop_monitor")

        # Reliable market-hours dispatch for the autonomous cycle. GitHub's own
        # schedule cron drops runs, which is what leaves the feed stale for a
        # whole session; this supervisor dispatches on a fixed cadence instead.
        # It only POSTs to the Actions API — the heavy cycle never runs here.
        if _env_flag("CYCLE_SCHEDULER_ENABLED", True):
            from api.cycle_scheduler import run_scheduler_loop

            _spawn_task(run_scheduler_loop(), name="cycle_scheduler")
            if not (os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")):
                svc.logger.warning(
                    "CYCLE_SCHEDULER_ENABLED=true but GITHUB_TOKEN is unset — "
                    "autonomous cycles will not be dispatched automatically."
                )
        else:
            svc.logger.info("CYCLE_SCHEDULER_ENABLED=false -> skipping cycle dispatch supervisor")

        # Self-learning must not depend on the scanner: the daily EOD review now
        # runs from this process on a timer, so weights keep adapting even when
        # the GitHub-driven cycle never fires.
        if _env_flag("EOD_REVIEW_SCHEDULER_ENABLED", True):
            from api.learning_scheduler import run_review_scheduler_loop

            _spawn_task(run_review_scheduler_loop(), name="eod_review_scheduler")
        else:
            svc.logger.info("EOD_REVIEW_SCHEDULER_ENABLED=false -> skipping EOD review supervisor")

        # Continuous paper-only Entry/SL/TP/BE monitor (0 HTTP calls when 0 alerts open).
        if _env_flag("PAPER_ALERT_MONITOR_ENABLED", True):
            _spawn_task(_paper_alert_monitor_task(), name="paper_alert_monitor")
        else:
            svc.logger.info("PAPER_ALERT_MONITOR_ENABLED=false -> skipping paper alert monitor")



        svc.logger.info("Server ready — accepting connections. Data loading in background.")

        try:

            yield

        finally:

            svc.logger.info("Shutting down: cancelling %d active background task(s)...", len(_background_tasks))

            for task in list(_background_tasks):

                task.cancel()

            if _background_tasks:

                await asyncio.gather(*_background_tasks, return_exceptions=True)

            svc.logger.info("All background tasks gracefully terminated.")



    return lifespan





def _docs_enabled() -> bool:
    """Expose /docs, /redoc and /openapi.json only when explicitly allowed.

    In production the schema enumerates every route and request model, which is a
    free map for an attacker. Enable with ENABLE_API_DOCS=true for a debug session.
    """
    raw = os.getenv("ENABLE_API_DOCS")
    if raw is not None:
        return raw.strip().lower() in {"1", "true", "yes", "on"}
    return not bool(getattr(settings, "IS_PRODUCTION", False))


def create_app() -> FastAPI:

    settings.validate_runtime_config()

    lifespan = _lifespan_context()

    app = FastAPI(
        title="AI Trading System — Live",
        version="4.1.0",
        lifespan=lifespan,
        docs_url="/docs" if _docs_enabled() else None,
        redoc_url="/redoc" if _docs_enabled() else None,
        openapi_url="/openapi.json" if _docs_enabled() else None,
    )

    cors_origins_raw = os.getenv(

        "CORS_ALLOWED_ORIGINS",

        "http://localhost:8000,http://127.0.0.1:8000,http://localhost:3000,http://localhost:5173,https://tradeai-pro.pages.dev,https://tradeai-pro.tradingpro.workers.dev",

    )

    cors_origins = [o.strip() for o in cors_origins_raw.split(",") if o.strip()]

    app.add_middleware(

        CORSMiddleware,

        allow_origins=cors_origins or ["http://localhost:8000"],

        allow_credentials=True,

        allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],

        allow_headers=[
            "Content-Type",
            "Authorization",
            "X-Admin-Key",
            "X-API-Key",
            "X-Cron-Secret",
            "X-Allow-Local-Autonomous",
        ],

    )

    _MUTATION_BUCKETS: dict[str, list[float]] = {}
    _MUTATION_RATE_LIMIT = int(os.getenv("API_MUTATION_RATE_LIMIT_PER_MIN", "120"))

    @app.middleware("http")
    async def add_security_and_cache_headers(request, call_next):
        path = request.url.path
        if (
            request.method in ("POST", "PUT", "DELETE")
            and _MUTATION_RATE_LIMIT > 0
            and not path.startswith("/api/health")
        ):
            import time as _rl_time
            from fastapi.responses import JSONResponse as _RLJSONResponse
            client_ip = (
                request.headers.get("cf-connecting-ip")
                or (request.client.host if request.client else "unknown")
            )
            now_m = _rl_time.monotonic()
            bucket = [t for t in _MUTATION_BUCKETS.get(client_ip, []) if now_m - t < 60.0]
            if len(bucket) >= _MUTATION_RATE_LIMIT:
                return _RLJSONResponse(
                    status_code=429,
                    content={"error": "Too many write requests. Please retry shortly."},
                    headers={"Retry-After": "60", "Cache-Control": "private, no-store"},
                )
            bucket.append(now_m)
            _MUTATION_BUCKETS[client_ip] = bucket
            if len(_MUTATION_BUCKETS) > 1024:
                _MUTATION_BUCKETS.clear()

        t_req_start = time.perf_counter()
        response = await call_next(request)
        try:
            from utils.profiler import record_api_request
            route_obj = request.scope.get("route")
            route_tpl = getattr(route_obj, "path", None) or (path if path.startswith("/api/") else "__static__")
            if route_tpl.startswith("/api/"):
                record_api_request(route_tpl, response.status_code, (time.perf_counter() - t_req_start) * 1000.0)
        except Exception:
            pass
        # Enforce strict private, no-store policy on error responses (status >= 400) and sensitive / stateful endpoints
        private_prefixes = (
            "/api/portfolio",
            "/api/trades",
            "/api/paper",
            "/api/capital",
            "/api/journal",
            "/api/checklist",
            "/api/paper-alerts",
            "/api/analytics/quant-validation",
            "/api/crypto/mtf-setups",
            "/api/commodity/mtf-setups",
            "/api/session-radar",
            "/api/observability",
            "/api/performance/reconciliation",
            "/api/performance/strategies",
            "/api/risk",
            "/api/admin",
            "/api/orders",
            "/api/positions",
        )
        if (
            response.status_code >= 400
            or any(path == p or path.startswith(p + "/") for p in private_prefixes)
            or request.method != "GET"
        ):
            response.headers["Cache-Control"] = "private, no-cache, no-store, must-revalidate"
            response.headers["Pragma"] = "no-cache"
        # Baseline hardening for JSON responses served directly from Render.
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    app.include_router(router)

    if os.path.exists(STATIC_DIR):

        app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    return app

