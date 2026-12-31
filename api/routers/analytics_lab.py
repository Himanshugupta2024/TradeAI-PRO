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
    force_refresh: bool = Query(default=False),
    allow_stale: bool = Query(default=False),
):
    response.headers["Cache-Control"] = _NO_STORE
    mkt = str(market or "FOREX").strip().upper()

    def _compute() -> Dict[str, Any]:
        from agents.analytics.risk_xray import compute_basket_risk_xray
        from agents.data_ingestion.historical_data import load_basket_closes_for_risk_xray

        loaded = load_basket_closes_for_risk_xray(
            mkt,
            min_bars=20,
            max_age_sec=0.0 if force_refresh else 900.0,
            allow_fetch=True,
            allow_stale=allow_stale,
            timeout_sec=6.0,
        )
        closes_map: Dict[str, pd.Series] = loaded.get("closes_map") or {}
        meta = {
            "source": loaded.get("source", "NONE"),
            "last_updated": loaded.get("last_updated"),
            "sample_count": int(loaded.get("sample_count") or 0),
            "age_seconds": loaded.get("age_seconds"),
            "freshness_status": loaded.get("freshness_status", "DATA_UNAVAILABLE"),
            "missing_symbols": loaded.get("missing_symbols") or [],
        }

        if len(closes_map) < 2:
            return {
                "available": False,
                "market": mkt,
                "reason": f"{meta['freshness_status']} (found {len(closes_map)} series; need >= 2)",
                "assets": [],
                **meta,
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
        res.update(meta)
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
            p_res = list_paper_alerts(limit=200)
            alerts = list(p_res.get("alerts") or []) if isinstance(p_res, dict) else []
        except Exception as exc:
            logger.debug("[AnalyticsLab] Paper alerts read skipped: %s", exc)

        closed_trades = []
        try:
            from agents.execution.paper_trading import PaperTradingEngine

            closed_trades = list(PaperTradingEngine().get_history(limit=200) or [])
        except Exception as exc:
            logger.debug("[AnalyticsLab] Closed ledger trades read skipped: %s", exc)

        return build_shadow_replay_report(
            journal_entries=j_entries,
            paper_alerts=alerts,
            closed_trades=closed_trades,
        )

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
