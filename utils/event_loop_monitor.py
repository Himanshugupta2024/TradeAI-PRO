"""
Asyncio Event-Loop Lag Monitor (Low-Overhead, Render 512MB Safe).

Measures drift between scheduled sleep interval and actual wall wakeup time to
detect blocking synchronous calls starving FastAPI's event loop. Also triggers
lightweight non-GC RSS sampling so memory growth over time is tracked honestly.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from typing import Any, Dict

logger = logging.getLogger(__name__)

_LAG_SAMPLES_MS: deque[float] = deque(maxlen=300)
_STALLS_OVER_100MS = 0
_MONITOR_INTERVAL_SEC = 1.0
_RUNNING = False
_SAMPLE_COUNTER = 0


def reset_event_loop_metrics() -> None:
    """Reset lag history (for unit tests)."""
    global _STALLS_OVER_100MS, _SAMPLE_COUNTER
    _LAG_SAMPLES_MS.clear()
    _STALLS_OVER_100MS = 0
    _SAMPLE_COUNTER = 0


def record_lag_sample_ms(lag_ms: float) -> None:
    global _STALLS_OVER_100MS
    val = round(max(0.0, float(lag_ms)), 2)
    _LAG_SAMPLES_MS.append(val)
    if val >= 100.0:
        _STALLS_OVER_100MS += 1


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(int(len(sorted_vals) * pct), len(sorted_vals) - 1)
    return round(sorted_vals[idx], 2)


def get_event_loop_telemetry() -> Dict[str, Any]:
    vals = list(_LAG_SAMPLES_MS)
    if not vals:
        return {
            "active": _RUNNING,
            "samples": 0,
            "current_lag_ms": 0.0,
            "p50_lag_ms": 0.0,
            "p95_lag_ms": 0.0,
            "max_lag_ms": 0.0,
            "stalls_over_100ms": _STALLS_OVER_100MS,
        }
    s = sorted(vals)
    return {
        "active": _RUNNING,
        "samples": len(vals),
        "current_lag_ms": vals[-1],
        "p50_lag_ms": _percentile(s, 0.50),
        "p95_lag_ms": _percentile(s, 0.95),
        "max_lag_ms": round(s[-1], 2),
        "stalls_over_100ms": _STALLS_OVER_100MS,
    }


async def run_event_loop_monitor(interval_sec: float = _MONITOR_INTERVAL_SEC) -> None:
    """Background coroutine sampling event-loop lag and RSS every ~10s."""
    global _RUNNING, _SAMPLE_COUNTER
    _RUNNING = True
    try:
        while True:
            t0 = time.monotonic()
            await asyncio.sleep(interval_sec)
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            lag_ms = max(0.0, elapsed_ms - interval_sec * 1000.0)
            record_lag_sample_ms(lag_ms)
            _SAMPLE_COUNTER += 1
            if _SAMPLE_COUNTER % 10 == 0:
                try:
                    from utils.memory_profiler import record_rss_sample
                    record_rss_sample()
                except Exception:
                    pass
    except asyncio.CancelledError:
        logger.debug("Event-loop lag monitor cancelled.")
    finally:
        _RUNNING = False
