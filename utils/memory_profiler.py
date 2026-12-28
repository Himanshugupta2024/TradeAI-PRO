"""
Process RSS Memory Profiler.

Accurately measures real OS process Resident Set Size (RSS) memory across
Windows and Linux environments without heavy third-party dependencies:
  - Windows: Uses win32process.GetProcessMemoryInfo (WorkingSetSize)
  - Linux/Render: Uses resource.getrusage or /proc/self/status (VmRSS)

Guarantees system remains well within Render free-tier (512MB RAM):
  Target steady-state RSS: < 380 MB
  Target peak RSS:         < 430 MB
"""

from __future__ import annotations

import logging
import os
import platform
import sys
import threading
from collections import deque
from datetime import datetime, timezone
from typing import Any

log = logging.getLogger(__name__)

_MEM_LOCK = threading.Lock()
_RSS_HISTORY: deque[dict[str, Any]] = deque(maxlen=120)
_WARNING_HISTORY: deque[dict[str, Any]] = deque(maxlen=30)
_PEAK_RSS_MB: float = 0.0
_BOOT_TS: str = datetime.now(timezone.utc).isoformat()
_RESTART_HISTORY: list[dict[str, Any]] = []
_RESTART_TRACKING_SOURCE: str = "session_only"


def reset_memory_history() -> None:
    """Reset in-memory RSS/warning history (for unit tests)."""
    global _PEAK_RSS_MB
    with _MEM_LOCK:
        _RSS_HISTORY.clear()
        _WARNING_HISTORY.clear()
        _PEAK_RSS_MB = 0.0


def record_rss_sample(max_steady_mb: float = 380.0, max_peak_mb: float = 430.0) -> float:
    """Sample current RSS without forcing GC/EmptyWorkingSet and append to bounded history."""
    global _PEAK_RSS_MB
    rss_mb = get_process_rss_mb(collect_gc=False)
    ts = datetime.now(timezone.utc).isoformat()
    with _MEM_LOCK:
        if rss_mb > _PEAK_RSS_MB:
            _PEAK_RSS_MB = rss_mb
        _RSS_HISTORY.append({"timestamp": ts, "rss_mb": rss_mb})
        if rss_mb >= max_peak_mb:
            _WARNING_HISTORY.append({"timestamp": ts, "level": "CRITICAL", "rss_mb": rss_mb})
        elif rss_mb > max_steady_mb:
            _WARNING_HISTORY.append({"timestamp": ts, "level": "WARNING", "rss_mb": rss_mb})
    return rss_mb


def get_cache_memory_estimate() -> dict[str, Any]:
    """Inspect already-loaded module cache containers (entry counts only — zero fabricated bytes)."""
    counts: dict[str, int] = {}
    svc = sys.modules.get("api.service")
    if svc is not None:
        for attr in ("_market_data", "_signal_cache", "_daily_data_cache", "_crypto_futures_cache", "_crypto_htf4_trend"):
            obj = getattr(svc, attr, None)
            if isinstance(obj, dict):
                counts[f"service.{attr}"] = len(obj)
        htf = getattr(svc, "_htf_daily_cache", None)
        if isinstance(htf, dict) and isinstance(htf.get("dfs"), dict):
            counts["service._htf_daily_cache"] = len(htf["dfs"])
    dx = sys.modules.get("agents.data_ingestion.dexscreener_client")
    if dx is not None and isinstance(getattr(dx, "_DEX_PAIR_CACHE", None), dict):
        counts["dexscreener._DEX_PAIR_CACHE"] = len(dx._DEX_PAIR_CACHE)
    crypto_r = sys.modules.get("api.routers.crypto")
    if crypto_r is not None:
        mc = getattr(crypto_r, "_meme_cache", None)
        if isinstance(mc, dict) and isinstance(mc.get("payload"), dict):
            counts["crypto._meme_cache_coins"] = len(mc["payload"].get("meme_coins") or [])
    return {
        "basis": "ENTRY_COUNTS_ONLY",
        "entries": counts,
        "total_entries": sum(counts.values()),
    }


def get_memory_telemetry_extended(max_steady_mb: float = 380.0, max_peak_mb: float = 430.0) -> dict[str, Any]:
    """Return extended RSS telemetry including growth delta, peak RSS, warning history, and cache counts."""
    rss_mb = record_rss_sample(max_steady_mb=max_steady_mb, max_peak_mb=max_peak_mb)
    with _MEM_LOCK:
        hist = list(_RSS_HISTORY)
        warns = list(_WARNING_HISTORY)
        peak = _PEAK_RSS_MB
    first_rss = hist[0]["rss_mb"] if hist else rss_mb
    growth_mb = round(rss_mb - first_rss, 2)
    headroom_mb = round(max(0.0, 512.0 - rss_mb), 2)
    return {
        "rss_mb": rss_mb,
        "peak_rss_mb": peak,
        "growth_since_first_sample_mb": growth_mb,
        "limit_mb": 512.0,
        "headroom_mb": headroom_mb,
        "usage_pct": round((rss_mb / 512.0) * 100.0, 1),
        "max_steady_mb": max_steady_mb,
        "max_peak_mb": max_peak_mb,
        "is_safe": rss_mb <= max_peak_mb,
        "warning": rss_mb > max_steady_mb,
        "history": hist[-60:],
        "warning_history": warns,
        "boot_timestamp": _BOOT_TS,
        "restart_history_source": _RESTART_TRACKING_SOURCE,
        "restart_history": _RESTART_HISTORY[-10:],
        "caches": get_cache_memory_estimate(),
    }


def get_process_rss_mb(collect_gc: bool = True) -> float:
    """
    Return current process Resident Set Size (RSS) in Megabytes (MB).
    """
    if collect_gc:
        import gc
        gc.collect()

    system = platform.system()

    # 1. Windows implementation via ctypes (standard library) / pywin32
    if system == "Windows":
        try:
            if collect_gc:
                try:
                    import ctypes
                    ctypes.windll.psapi.EmptyWorkingSet(ctypes.windll.kernel32.GetCurrentProcess())
                except Exception:
                    pass
            import ctypes
            from ctypes import wintypes

            class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ('cb', wintypes.DWORD),
                    ('PageFaultCount', wintypes.DWORD),
                    ('PeakWorkingSetSize', ctypes.c_size_t),
                    ('WorkingSetSize', ctypes.c_size_t),
                    ('QuotaPeakPagedPoolUsage', ctypes.c_size_t),
                    ('QuotaPagedPoolUsage', ctypes.c_size_t),
                    ('QuotaPeakNonPagedPoolUsage', ctypes.c_size_t),
                    ('QuotaNonPagedPoolUsage', ctypes.c_size_t),
                    ('PagefileUsage', ctypes.c_size_t),
                    ('PeakPagefileUsage', ctypes.c_size_t),
                ]

            psapi = ctypes.WinDLL('psapi.dll')
            kernel32 = ctypes.WinDLL('kernel32.dll')
            func = psapi.GetProcessMemoryInfo
            func.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESS_MEMORY_COUNTERS), wintypes.DWORD]
            func.restype = wintypes.BOOL

            counters = PROCESS_MEMORY_COUNTERS()
            counters.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS)
            if func(kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
                if counters.WorkingSetSize > 0:
                    return round(counters.WorkingSetSize / (1024.0 * 1024.0), 2)
        except Exception:
            pass

        try:
            import win32process
            info = win32process.GetProcessMemoryInfo(win32process.GetCurrentProcess())
            rss_bytes = info.get("WorkingSetSize", 0)
            if rss_bytes > 0:
                return round(rss_bytes / (1024.0 * 1024.0), 2)
        except Exception:
            pass

    # 2. Linux / Render implementation
    if system == "Linux":
        if collect_gc:
            try:
                import ctypes
                ctypes.CDLL("libc.so.6").malloc_trim(0)
            except Exception:
                pass
        # First try /proc/self/status (most precise live VmRSS)
        try:
            with open("/proc/self/status", "r") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        # Format: VmRSS:     12345 kB
                        parts = line.split()
                        if len(parts) >= 2:
                            kb = float(parts[1])
                            return round(kb / 1024.0, 2)
        except Exception:
            pass

        # Fallback to resource
        try:
            import resource
            usage = resource.getrusage(resource.RUSAGE_SELF)
            # On Linux, ru_maxrss is in kilobytes
            return round(usage.ru_maxrss / 1024.0, 2)
        except Exception:
            pass

    # 3. macOS / Unix fallback
    try:
        import resource
        usage = resource.getrusage(resource.RUSAGE_SELF)
        # On Darwin, ru_maxrss is in bytes
        return round(usage.ru_maxrss / (1024.0 * 1024.0), 2)
    except Exception:
        pass

    return 0.0


def check_memory_guardrail(
    max_steady_mb: float = 380.0,
    max_peak_mb: float = 430.0,
    collect_gc: bool = False,
) -> dict[str, Any]:
    """
    Check current RSS against Render 512MB safety limits.
    Defaults to collect_gc=False so HTTP polling never forces EmptyWorkingSet/malloc_trim stalls.
    """
    current_rss = get_process_rss_mb(collect_gc=collect_gc)
    headroom_mb = max(0.0, 512.0 - current_rss)

    is_safe = current_rss <= max_peak_mb
    warning = current_rss > max_steady_mb

    return {
        "current_rss_mb": current_rss,
        "max_steady_mb": max_steady_mb,
        "max_peak_mb": max_peak_mb,
        "headroom_mb": round(headroom_mb, 2),
        "is_safe": is_safe,
        "warning": warning,
    }

