"""
TradeAI PRO — Vibe-Trading Analytics Lab Router (Read-Only, Paper-Only).

Exposes:
  - GET /api/analytics/risk-xray?market=FOREX|CRYPTO|COMMODITY
  - GET /api/analytics/shadow-replay
  - GET /api/analytics/validation-summary

Zero paid APIs, zero network storms during HTTP requests (reads caches/persisted reports only).
Strictly private, no-store headers on every response.
"""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any, Dict

import pandas as pd
from fastapi import APIRouter, Query, Response

logger = logging.getLogger(__name__)
router = APIRouter(tags=["analytics_lab"])

_NO_STORE = "private, no-cache, no-store, must-revalidate"
_FOREX_WF_PATH = Path("data/reports/forex_wf_audit.json")
_STOP_WIDTH_PATH = Path("data/reports/stop_width_wf_audit.json")


@router.get("/api/analytics/risk-xray")
async def get_risk_xray_route(
    response: Response,
    market: str = Query(default="FOREX", description="FOREX, CRYPTO, or COMMODITY"),
):
    response.headers["Cache-Control"] = _NO_STORE
    mkt = str(market or "FOREX").strip().upper()

    def _compute() -> Dict[str, Any]:
        from agents.analytics.risk_xray import compute_basket_risk_xray

        closes_map: Dict[str, pd.Series] = {}
        if mkt == "FOREX":
            from agents.data_ingestion.forex_fetcher import get_cached_forex_closes
            closes_map = get_cached_forex_closes(min_bars=20)
        elif mkt == "COMMODITY":
            try:
                from agents.data_ingestion.commodity_fetcher import _comm_cache
                for key, entry in list((_comm_cache or {}).items()):
                    if isinstance(entry, dict) and "frames" in entry:
                        for sym, tf_map in (entry.get("frames") or {}).items():
                            df = (tf_map or {}).get("1d") or (tf_map or {}).get("4h")
                            if df is not None and not getattr(df, "empty", True) and "close" in df.columns:
                                ser = df.set_index("timestamp")["close"] if "timestamp" in df.columns else df["close"]
                                closes_map[str(sym).upper()] = pd.to_numeric(ser, errors="coerce").dropna()
            except Exception as exc:
                logger.debug("[AnalyticsLab] Commodity cache read skipped: %s", exc)
        elif mkt == "CRYPTO":
            try:
                from agents.data_ingestion.binance_fetcher import _kline_cache
                for k, entry in list((_kline_cache or {}).items()):
                    if isinstance(k, tuple) and len(k) >= 2 and str(k[1]).lower() in ("1d", "4h", "1h"):
                        df = entry.get("df") if isinstance(entry, dict) else entry
                        if isinstance(df, pd.DataFrame) and not df.empty and "close" in df.columns:
                            sym = str(k[0]).upper()
                            if sym not in closes_map:
                                ser = df.set_index("timestamp")["close"] if "timestamp" in df.columns else df["close"]
                                closes_map[sym] = pd.to_numeric(ser, errors="coerce").dropna()
            except Exception as exc:
                logger.debug("[AnalyticsLab] Crypto cache read skipped: %s", exc)

        if len(closes_map) < 2:
            return {
                "available": False,
                "market": mkt,
                "reason": f"cached_series_below_2 (found {len(closes_map)}) — open {mkt} tab to warm cache",
                "assets": [],
                "paper_only": True,
            }
        # Align by index (or integer tail if mixed tz/range)
        try:
            df_c = pd.DataFrame(closes_map).dropna(how="all")
            if df_c.dropna(how="any").shape[0] < 20:
                min_len = min(len(s) for s in closes_map.values())
                if min_len >= 20:
                    df_c = pd.DataFrame({k: v.tail(min_len).to_numpy() for k, v in closes_map.items()})
        except Exception:
            min_len = min(len(s) for s in closes_map.values())
            df_c = pd.DataFrame({k: v.tail(min_len).to_numpy() for k, v in closes_map.items()}) if min_len >= 20 else pd.DataFrame()

        res = compute_basket_risk_xray(df_c, min_history=20)
        res["market"] = mkt
        return res

    return await asyncio.to_thread(_compute)


@router.get("/api/analytics/shadow-replay")
async def get_shadow_replay_route(response: Response):
    response.headers["Cache-Control"] = _NO_STORE

    def _compute() -> Dict[str, Any]:
        from agents.analytics.shadow_replay import build_shadow_replay_report
        from agents.execution.signal_lifecycle import list_paper_alerts

        j_entries = []
        try:
            from agents.analytics.manual_journal import list_journal_entries
            j_res = list_journal_entries()
            j_entries = list(j_res.get("entries") or []) if isinstance(j_res, dict) else []
        except Exception as exc:
            logger.debug("[AnalyticsLab] Journal read skipped: %s", exc)

        alerts = []
        try:
            p_res = list_paper_alerts(limit=50)
            alerts = list(p_res.get("alerts") or []) if isinstance(p_res, dict) else []
        except Exception as exc:
            logger.debug("[AnalyticsLab] Paper alerts read skipped: %s", exc)

        return build_shadow_replay_report(journal_entries=j_entries, paper_alerts=alerts)

    return await asyncio.to_thread(_compute)


@router.get("/api/analytics/validation-summary")
async def get_validation_summary_route(response: Response):
    response.headers["Cache-Control"] = _NO_STORE

    def _load() -> Dict[str, Any]:
        from agents.analytics.statistical_validation import bootstrap_sharpe_ci, monte_carlo_permutation_test
        from agents.execution.signal_lifecycle import list_paper_alerts

        forex_wf = None
        if _FOREX_WF_PATH.is_file():
            try:
                forex_wf = json.loads(_FOREX_WF_PATH.read_text(encoding="utf-8"))
            except Exception as exc:
                logger.debug("[AnalyticsLab] Could not read forex_wf_audit.json: %s", exc)

        stop_wf = None
        if _STOP_WIDTH_PATH.is_file():
            try:
                stop_wf = json.loads(_STOP_WIDTH_PATH.read_text(encoding="utf-8"))
            except Exception:
                stop_wf = None

        # Run Monte Carlo + Bootstrap CI on closed paper lifecycle R-multiples (fast pure numpy)
        r_vals = []
        try:
            p_res = list_paper_alerts(limit=50)
            for a in (p_res.get("alerts") or []):
                if a.get("status") in ("TP2_HIT", "SL_HIT", "LIQUIDATED", "BE_TRAIL_EXIT", "MANUAL_EXIT", "EXPIRED") and a.get("r_multiple") is not None:
                    r_vals.append(float(a["r_multiple"]))
        except Exception:
            pass

        mc = monte_carlo_permutation_test(r_vals, initial_capital=100.0, n_simulations=1000, seed=42) if len(r_vals) >= 3 else {"available": False, "error": f"need_at_least_3_closed_paper_trades (have {len(r_vals)})"}
        bci = bootstrap_sharpe_ci([r / 100.0 for r in r_vals], n_bootstrap=500, seed=42) if len(r_vals) >= 5 else {"available": False, "error": f"need_at_least_5_closed_paper_trades (have {len(r_vals)})"}

        return {
            "status": "OK",
            "forex_wf_audit": forex_wf,
            "stop_width_wf_summary": stop_wf,
            "paper_alerts_monte_carlo": mc,
            "paper_alerts_sharpe_ci": bci,
            "wf_baseline_note": "Prior 10y rolling WF: FOREX 1d DSR=0.00 across all stop widths (paper research only).",
            "paper_only": True,
        }

    return await asyncio.to_thread(_load)
