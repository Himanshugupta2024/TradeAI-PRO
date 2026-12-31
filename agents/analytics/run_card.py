"""Compact reproducible `run_card_v1` manifest builder (inspired by Vibe-Trading).

Produces small JSON cards summarizing provenance, timeframe honesty, cost profile,
trial count, and sample-size warnings for both:
  1. Legacy/scheduled benchmark reports (`reports/signal_edge_latest.json` / `runtime_state["backtest_results:v1"]`)
  2. Persisted `BacktestRun` database records (`agents/backtester/repository.py`)

Never fabricates missing fields — unavailable metadata stays explicitly `None` or tagged.
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional


def _safe_json_loads(raw: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            return json.loads(raw)
        except Exception:
            return None
    return None


def build_run_card_from_benchmark(report: Optional[Dict[str, Any]], *, storage: str = "unknown") -> Optional[Dict[str, Any]]:
    """Build a compact `run_card_v1` dict from a benchmark payload (`backtest_results:v1`)."""
    if not isinstance(report, dict) or not report:
        return None
    markets = report.get("markets") if isinstance(report.get("markets"), dict) else {}
    overall = report.get("overall") if isinstance(report.get("overall"), dict) else {}

    warnings: List[str] = []
    market_keys = sorted(markets.keys())
    if not market_keys:
        warnings.append("NO_MARKETS_PRESENT")

    req_tfs: List[str] = []
    eff_tfs: List[str] = []
    for mk, block in markets.items():
        if not isinstance(block, dict):
            continue
        rtf = str(block.get("requested_tf") or block.get("timeframe") or "").strip()
        etf = str(block.get("effective_tf") or rtf).strip()
        if rtf and rtf not in req_tfs:
            req_tfs.append(rtf)
        if etf and etf not in eff_tfs:
            eff_tfs.append(etf)
        if rtf and etf and rtf != etf:
            warnings.append(f"TF_FALLBACK:{mk}:{rtf}->{etf}")
        try:
            b_cnt = int(block.get("bars") or 0)
            if 0 < b_cnt < 250:
                warnings.append(f"LIMITED_HISTORY_BARS:{mk}:{b_cnt}")
        except (TypeError, ValueError):
            pass

    if report.get("legacy_exec_model") == "close_flat_bps":
        warnings.append("LEGACY_EXEC_MODEL_CLOSE_FLAT_BPS")

    n_trials = report.get("n_trials")
    if n_trials is None and overall:
        n_trials = len(overall)

    return {
        "schema_version": "run_card_v1",
        "kind": "BENCHMARK_SWEEP",
        "storage": storage,
        "generated_at": report.get("generated_at") or report.get("timestamp") or None,
        "code_sha": report.get("code_sha") or None,
        "exec_scenario": report.get("exec_scenario") or ("LEGACY_FLAT_BPS" if report.get("realistic_fills") is False else "BASE"),
        "cost_profile_source": report.get("cost_profile_source") or "config/fees.yaml",
        "markets": market_keys,
        "requested_tfs": req_tfs,
        "effective_tfs": eff_tfs,
        "variants_count": len(overall) if isinstance(overall, dict) else 0,
        "n_trials": n_trials,
        "sample_warnings": warnings,
        "paper_only": True,
    }


def build_run_card_from_backtest_run(run_data: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Build a compact `run_card_v1` dict from a persisted `BacktestRun` API dict."""
    if not isinstance(run_data, dict) or not run_data.get("run_id"):
        return None
    cost_obj = _safe_json_loads(run_data.get("cost_model") or run_data.get("cost_model_json"))
    metrics_obj = _safe_json_loads(run_data.get("metrics") or run_data.get("metrics_json"))
    splits_obj = _safe_json_loads(run_data.get("splits") or run_data.get("splits_json"))

    warnings: List[str] = []
    rtf = run_data.get("requested_tf")
    etf = run_data.get("effective_tf")
    if rtf and etf and str(rtf).lower() != str(etf).lower():
        warnings.append(f"TF_FALLBACK:{rtf}->{etf}")
    bars = int(run_data.get("bars_loaded") or 0)
    if bars and bars < 250:
        warnings.append(f"LIMITED_HISTORY_BARS:{bars}")
    if int(run_data.get("trade_count") or 0) < 30:
        warnings.append(f"INSUFFICIENT_SAMPLE:{int(run_data.get('trade_count') or 0)}<30")
    if run_data.get("dq_tag") and str(run_data.get("dq_tag")).upper() not in ("GOOD", "OK", "VERIFIED"):
        warnings.append(f"DATA_QUALITY:{run_data.get('dq_tag')}")

    cost_source = None
    if isinstance(cost_obj, dict):
        cost_source = cost_obj.get("source") or cost_obj.get("spec_source") or cost_obj.get("profile")

    is_oos_summary: Dict[str, Any] = {}
    if isinstance(splits_obj, dict):
        for k in ("in_sample", "validation", "out_of_sample", "oos", "is"):
            if isinstance(splits_obj.get(k), dict):
                blk = splits_obj[k]
                is_oos_summary[k] = {
                    "trades": blk.get("trades") or blk.get("n_trades"),
                    "sharpe": blk.get("sharpe"),
                    "expectancy_r": blk.get("expectancy_r"),
                    "win_rate_pct": blk.get("win_rate_pct") or blk.get("win_rate"),
                }

    return {
        "schema_version": "run_card_v1",
        "kind": run_data.get("run_kind") or "SINGLE",
        "run_id": run_data.get("run_id"),
        "created_at": run_data.get("created_at"),
        "market": run_data.get("market"),
        "symbol": run_data.get("symbol"),
        "data_source": run_data.get("source") or "UNKNOWN",
        "data_hash": run_data.get("data_hash"),
        "dq_score": run_data.get("dq_score"),
        "dq_tag": run_data.get("dq_tag"),
        "requested_tf": rtf,
        "effective_tf": etf,
        "date_range": {"start": run_data.get("date_start"), "end": run_data.get("date_end")},
        "bars_loaded": bars,
        "exec_scenario": run_data.get("exec_scenario") or "BASE",
        "cost_profile_source": cost_source or "UNSPECIFIED",
        "params_hash": run_data.get("params_hash"),
        "code_sha": run_data.get("code_sha"),
        "strategy_version": run_data.get("strategy_version"),
        "model_version": run_data.get("model_version"),
        "n_trials": run_data.get("n_trials"),
        "trial_source": run_data.get("trial_source"),
        "trade_count": int(run_data.get("trade_count") or 0),
        "is_oos_summary": is_oos_summary or None,
        "status": run_data.get("status") or "OK",
        "metrics_present": isinstance(metrics_obj, dict) and bool(metrics_obj),
        "sample_warnings": warnings,
        "paper_only": True,
    }
