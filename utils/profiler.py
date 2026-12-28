"""
Performance Profiling and Latency Telemetry for TradeAI-PRO.

Provides zero-overhead instrumentation using time.perf_counter() plus bounded
thread-safe rolling ring buffers (<1 MB RAM) for API P50/P95/P99 latency,
DB latency, cache hit rate, external provider latency, error rate, and CPU.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from collections import deque
from contextlib import contextmanager
from typing import Any, Dict

logger = logging.getLogger("perf")

SLOW_OPERATION_THRESHOLD_MS = float(os.getenv("SLOW_OPERATION_THRESHOLD_MS", "150.0"))
_RING_MAXLEN = 500
_LOCK = threading.Lock()

_API_LATENCIES: dict[str, deque[float]] = {}
_API_COUNTS: dict[str, int] = {}
_API_ERRORS: dict[str, int] = {}
_API_SLOW: dict[str, int] = {}

_DB_LATENCIES: dict[str, deque[float]] = {}
_DB_ERRORS: dict[str, int] = {}

_PROVIDER_LATENCIES: dict[str, deque[float]] = {}
_PROVIDER_ERRORS: dict[str, int] = {}

_CACHE_HITS: dict[str, int] = {}
_CACHE_MISSES: dict[str, int] = {}

_MAX_BUCKETS = 80
_CPU_LAST_PROC_TIME = time.process_time()
_CPU_LAST_WALL_TIME = time.monotonic()


def reset_observability_metrics() -> None:
    """Reset rolling telemetry buffers (for unit tests)."""
    global _CPU_LAST_PROC_TIME, _CPU_LAST_WALL_TIME
    with _LOCK:
        _API_LATENCIES.clear()
        _API_COUNTS.clear()
        _API_ERRORS.clear()
        _API_SLOW.clear()
        _DB_LATENCIES.clear()
        _DB_ERRORS.clear()
        _PROVIDER_LATENCIES.clear()
        _PROVIDER_ERRORS.clear()
        _CACHE_HITS.clear()
        _CACHE_MISSES.clear()
        _CPU_LAST_PROC_TIME = time.process_time()
        _CPU_LAST_WALL_TIME = time.monotonic()


def _bucket_append(store: dict[str, deque[float]], key: str, value: float) -> None:
    dq = store.get(key)
    if dq is None:
        if len(store) >= _MAX_BUCKETS:
            key = "__other__"
            dq = store.get(key)
        if dq is None:
            dq = deque(maxlen=_RING_MAXLEN)
            store[key] = dq
    dq.append(round(max(0.0, float(value)), 2))


def record_api_request(route_template: str, status_code: int, duration_ms: float) -> None:
    key = str(route_template or "unknown")[:80]
    with _LOCK:
        _bucket_append(_API_LATENCIES, key, duration_ms)
        _API_COUNTS[key] = _API_COUNTS.get(key, 0) + 1
        if int(status_code) >= 500:
            _API_ERRORS[key] = _API_ERRORS.get(key, 0) + 1
        if duration_ms >= SLOW_OPERATION_THRESHOLD_MS:
            _API_SLOW[key] = _API_SLOW.get(key, 0) + 1


def record_db_op(op_name: str, duration_ms: float, error: bool = False) -> None:
    key = str(op_name or "db")[:60]
    with _LOCK:
        _bucket_append(_DB_LATENCIES, key, duration_ms)
        if error:
            _DB_ERRORS[key] = _DB_ERRORS.get(key, 0) + 1


def record_provider(provider: str, duration_ms: float, error: bool = False) -> None:
    key = str(provider or "provider")[:60]
    with _LOCK:
        _bucket_append(_PROVIDER_LATENCIES, key, duration_ms)
        if error:
            _PROVIDER_ERRORS[key] = _PROVIDER_ERRORS.get(key, 0) + 1


def record_cache(cache_name: str, hit: bool) -> None:
    key = str(cache_name or "cache")[:60]
    with _LOCK:
        if hit:
            _CACHE_HITS[key] = _CACHE_HITS.get(key, 0) + 1
        else:
            _CACHE_MISSES[key] = _CACHE_MISSES.get(key, 0) + 1


def _summarize_deque(vals: list[float]) -> Dict[str, Any]:
    if not vals:
        return {"samples": 0, "p50_ms": 0.0, "p95_ms": 0.0, "p99_ms": 0.0, "max_ms": 0.0}
    s = sorted(vals)
    n = len(s)
    return {
        "samples": n,
        "p50_ms": round(s[int(n * 0.50)], 2),
        "p95_ms": round(s[min(int(n * 0.95), n - 1)], 2),
        "p99_ms": round(s[min(int(n * 0.99), n - 1)], 2),
        "max_ms": round(s[-1], 2),
    }


def _sample_cpu_pct() -> float:
    global _CPU_LAST_PROC_TIME, _CPU_LAST_WALL_TIME
    now_proc = time.process_time()
    now_wall = time.monotonic()
    dt_wall = now_wall - _CPU_LAST_WALL_TIME
    if dt_wall <= 0.05:
        return 0.0
    pct = ((now_proc - _CPU_LAST_PROC_TIME) / dt_wall) * 100.0
    _CPU_LAST_PROC_TIME = now_proc
    _CPU_LAST_WALL_TIME = now_wall
    return round(max(0.0, pct), 1)


def get_observability_snapshot() -> Dict[str, Any]:
    """Return bounded rolling runtime telemetry for admin observability endpoints."""
    with _LOCK:
        all_api_vals: list[float] = []
        routes = {}
        total_reqs = 0
        total_errs = 0
        total_slow = 0
        for route, dq in _API_LATENCIES.items():
            vals = list(dq)
            all_api_vals.extend(vals)
            cnt = _API_COUNTS.get(route, len(vals))
            errs = _API_ERRORS.get(route, 0)
            slow = _API_SLOW.get(route, 0)
            total_reqs += cnt
            total_errs += errs
            total_slow += slow
            routes[route] = {
                **_summarize_deque(vals),
                "count": cnt,
                "errors": errs,
                "slow_count": slow,
                "error_rate_pct": round((errs / cnt) * 100.0, 2) if cnt else 0.0,
            }

        db_all: list[float] = []
        db_ops = {}
        for k, dq in _DB_LATENCIES.items():
            vals = list(dq)
            db_all.extend(vals)
            db_ops[k] = {**_summarize_deque(vals), "errors": _DB_ERRORS.get(k, 0)}

        prov_ops = {}
        for k, dq in _PROVIDER_LATENCIES.items():
            vals = list(dq)
            prov_ops[k] = {**_summarize_deque(vals), "errors": _PROVIDER_ERRORS.get(k, 0)}

        caches = {}
        tot_hits = 0
        tot_miss = 0
        for k in set(_CACHE_HITS.keys()) | set(_CACHE_MISSES.keys()):
            h = _CACHE_HITS.get(k, 0)
            m = _CACHE_MISSES.get(k, 0)
            tot_hits += h
            tot_miss += m
            tot = h + m
            caches[k] = {
                "hits": h,
                "misses": m,
                "hit_rate_pct": round((h / tot) * 100.0, 1) if tot else None,
            }

    top_routes = dict(
        sorted(routes.items(), key=lambda kv: kv[1]["p95_ms"], reverse=True)[:15]
    )
    cache_tot = tot_hits + tot_miss
    return {
        "api": {
            **_summarize_deque(all_api_vals),
            "total_requests": total_reqs,
            "total_errors": total_errs,
            "error_rate_pct": round((total_errs / total_reqs) * 100.0, 2) if total_reqs else 0.0,
            "slow_count": total_slow,
            "slow_threshold_ms": SLOW_OPERATION_THRESHOLD_MS,
            "routes": top_routes,
        },
        "database": {
            **_summarize_deque(db_all),
            "ops": db_ops,
        },
        "cache": {
            "hits": tot_hits,
            "misses": tot_miss,
            "hit_rate_pct": round((tot_hits / cache_tot) * 100.0, 1) if cache_tot else None,
            "by_name": caches,
        },
        "providers": prov_ops,
        "cpu_pct_since_last_sample": _sample_cpu_pct(),
    }


class PerfTracker:
    """Collects fine-grained operation timings and formats structured performance metrics."""

    def __init__(self, operation_name: str, slow_threshold_ms: float = SLOW_OPERATION_THRESHOLD_MS):
        self.operation_name = operation_name
        self.slow_threshold_ms = slow_threshold_ms
        self.timings: dict[str, float] = {}
        self.start_time = time.perf_counter()
        self.metadata: dict[str, Any] = {}

    def record(self, step_name: str, duration_ms: float) -> None:
        """Record duration of a named sub-step in milliseconds."""
        self.timings[step_name] = round(duration_ms, 2)

    def set_meta(self, key: str, value: Any) -> None:
        """Set contextual metadata (e.g. cache_hit=True, symbols=50)."""
        self.metadata[key] = value

    def finish(self) -> float:
        """Complete timing, log if slow or debug enabled, and return total duration in ms."""
        total_ms = (time.perf_counter() - self.start_time) * 1000.0
        self.timings["total"] = round(total_ms, 2)

        is_slow = total_ms >= self.slow_threshold_ms
        if is_slow or logger.isEnabledFor(logging.DEBUG):
            step_str = " ".join(f"{k}={v}ms" for k, v in self.timings.items() if k != "total")
            meta_str = " ".join(f"{k}={v}" for k, v in self.metadata.items())
            log_line = f"PERF {self.operation_name} total={self.timings['total']}ms {step_str} {meta_str}".strip()

            if is_slow:
                logger.info(log_line)
            else:
                logger.debug(log_line)

        return total_ms


@contextmanager
def measure_perf(step_name: str, tracker: PerfTracker | None = None):
    """Context manager to measure execution time of a code block."""
    t0 = time.perf_counter()
    try:
        yield
    finally:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if tracker is not None:
            tracker.record(step_name, elapsed_ms)
