"""Offline tests for Vibe-Trading-inspired upgrades: fees.yaml, run_card_v1, and Shadow first divergence."""
from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from fastapi.testclient import TestClient

from agents.analytics.run_card import (
    build_run_card_from_backtest_run,
    build_run_card_from_benchmark,
)
from agents.analytics.shadow_replay import (
    build_first_divergence_report,
    build_shadow_replay_report,
)
from agents.backtester.costs import DELIVERY, INTRADAY
from agents.execution.contract_specs import (
    _COMMODITY_SPECS,
    _CRYPTO_PERP_SPEC,
    _CRYPTO_SPOT_SPEC,
    _FOREX_MAJOR_SPEC,
    _INDEX_FUTURES_SPECS,
    _NSE_EQUITY_SPEC,
)
from agents.execution.trade_costs import ZERO_COST, estimate_trade_costs
from config import market_rules
from server import app


def test_fees_and_price_limits_yaml_exact_parity_and_fallback(tmp_path):
    market_rules.clear_market_rules_cache()
    fees = market_rules.load_fees_config()
    limits = market_rules.load_price_limits_config()
    assert fees["schema_version"] == "fees_v1"
    assert limits["schema_version"] == "price_limits_v1"
    assert limits["paper_only"] is True

    # Exact parity with legacy Python defaults
    assert round(DELIVERY.roundtrip_bps(), 2) == 29.31
    assert round(INTRADAY.roundtrip_bps(), 2) == 8.25
    assert _NSE_EQUITY_SPEC.tick_size == Decimal("0.05")
    assert _CRYPTO_SPOT_SPEC.taker_fee_bps_per_side == Decimal("10.0")
    assert _CRYPTO_PERP_SPEC.funding_interval_hours == 8
    assert _FOREX_MAJOR_SPEC.default_spread_bps == Decimal("1.5")
    assert _INDEX_FUTURES_SPECS["NIFTY"].lot_size == Decimal("75")
    assert _COMMODITY_SPECS["GOLD"].tick_size == Decimal("0.10")

    # Missing & corrupt YAML fall back cleanly without raising
    assert market_rules.load_fees_config(tmp_path / "missing.yaml") == {}
    bad = tmp_path / "bad.yaml"
    bad.write_text(":::invalid: [yaml", encoding="utf-8")
    assert market_rules.load_price_limits_config(bad) == {}

    # Opt-in global reference cost preserves default ZERO_COST behavior for non-NSE
    assert estimate_trade_costs(entry_price=1.10, exit_price=1.11, quantity=1000, symbol="EUR/USD") == ZERO_COST
    fx_ref = estimate_trade_costs(
        entry_price=1.10, exit_price=1.11, quantity=1000, symbol="EUR/USD", include_global_ref=True
    )
    assert fx_ref["profile"] == "FOREX_ESTIMATED_REF"
    assert fx_ref["roundtrip_bps"] == 2.5  # 1.0 bps fee RT + 1.5 bps spread
    assert fx_ref["spread_cost"] > 0
    assert fx_ref["spec_source"] == "ESTIMATED_REFERENCE_PROFILE"


def test_run_card_v1_for_benchmark_and_persisted_run():
    bench = {
        "generated_at": "2026-12-31T01:30:00Z",
        "legacy_exec_model": "close_flat_bps",
        "overall": {"RAW_TL": {}, "V2_FILTERED": {}},
        "markets": {
            "FOREX_4h": {"requested_tf": "4h", "effective_tf": "1h", "bars": 200},
            "CRYPTO_1h": {"requested_tf": "1h", "effective_tf": "1h", "bars": 1000},
        },
    }
    card = build_run_card_from_benchmark(bench, storage="runtime_state")
    assert card["schema_version"] == "run_card_v1"
    assert card["variants_count"] == 2
    assert card["n_trials"] == 2
    assert "TF_FALLBACK:FOREX_4h:4h->1h" in card["sample_warnings"]
    assert "LEGACY_EXEC_MODEL_CLOSE_FLAT_BPS" in card["sample_warnings"]
    assert "LIMITED_HISTORY_BARS:FOREX_4h:200" in card["sample_warnings"]
    assert card["paper_only"] is True

    run_card = build_run_card_from_backtest_run({
        "run_id": "run_abc123",
        "run_kind": "SINGLE",
        "market": "CRYPTO",
        "symbol": "BTCUSDT",
        "source": "BINANCE_SPOT",
        "requested_tf": "4h",
        "effective_tf": "4h",
        "bars_loaded": 500,
        "trade_count": 18,
        "dq_tag": "DEGRADED",
        "cost_model": {"source": "ESTIMATED_REFERENCE_PROFILE"},
        "splits": {"out_of_sample": {"trades": 6, "sharpe": 0.4, "expectancy_r": 0.1}},
    })
    assert run_card["schema_version"] == "run_card_v1"
    assert "INSUFFICIENT_SAMPLE:18<30" in run_card["sample_warnings"]
    assert "DATA_QUALITY:DEGRADED" in run_card["sample_warnings"]
    assert run_card["is_oos_summary"]["out_of_sample"]["trades"] == 6
    assert build_run_card_from_backtest_run({}) is None


def test_shadow_first_divergence_all_tags_and_api_contracts(monkeypatch):
    alerts = [
        {
            "id": "a_cost", "symbol": "BTCUSDT", "status": "SL_HIT", "timeframe": "1h",
            "entry": 100.0, "original_sl": 99.0, "r_multiple": -1.0, "full_cost_r": 0.27,
        },
        {
            "id": "a_slip", "symbol": "ETHUSDT", "status": "TP2_HIT", "timeframe": "1h",
            "entry": 100.0, "original_sl": 98.0, "r_multiple": 1.5, "net_r_multiple": 1.38,
        },
        {
            "id": "a_delay", "symbol": "SOLUSDT", "status": "SL_HIT", "timeframe": "1h",
            "entry": 100.0, "original_sl": 95.0, "r_multiple": -1.0,
            "created_at": "2026-12-30T00:00:00+00:00",
            "events": [{"type": "ENTRY_TRIGGERED", "timestamp": "2026-12-30T04:00:00+00:00"}],
        },
        {
            "id": "a_same", "symbol": "XRPUSDT", "status": "SL_HIT", "timeframe": "1h",
            "entry": 10.0, "original_sl": 9.5, "r_multiple": -1.0,
            "events": [{"type": "SL_HIT", "message": "SAME_BAR conservative SL first"}],
        },
        {
            "id": "a_man", "symbol": "GOLD", "status": "MANUAL_EXIT", "timeframe": "1h",
            "entry": 3500.0, "original_sl": 3480.0, "r_multiple": 0.5,
        },
        {
            "id": "a_ok", "symbol": "EUR/USD", "status": "TP2_HIT", "timeframe": "1h",
            "entry": 1.10, "original_sl": 1.09, "r_multiple": 2.0,
        },
        {
            "id": "a_miss", "symbol": "SILVER", "status": "EXPIRED", "timeframe": "1h",
        },
    ]
    trades = [
        {"symbol": "RELIANCE", "exit_reason": "CLOSED_EOD_SQUAREOFF", "gross_pnl": 50.0, "net_pnl": 35.0, "estimated_costs": 15.0},
        {"symbol": "TCS", "exit_reason": "SL_HIT", "gross_pnl": -100.0, "net_pnl": -140.0, "estimated_costs": 20.0},
        {"symbol": "INFY", "exit_reason": "TARGET_HIT", "gross_pnl": 200.0, "net_pnl": 200.0, "data_quality": "GROSS_ONLY_UNMODELED"},
    ]
    rep = build_first_divergence_report(alerts, closed_trades=trades)
    by_id = {it["id"]: it["first_divergence"] for it in rep["paper_alerts"]["recent_items"]}
    assert by_id == {
        "a_cost": "COST_DRAG_OVER_CAP",
        "a_slip": "SLIPPAGE_OR_SPREAD_GAP",
        "a_delay": "TIME_WINDOW_DELAY",
        "a_same": "SAME_BAR_SL_FIRST",
        "a_man": "EARLY_EXIT_OR_MANUAL",
        "a_ok": "MATCHED_RULES",
        "a_miss": "INSUFFICIENT_EVIDENCE",
    }
    assert rep["ledger_trades"]["by_cause"]["EARLY_EXIT_OR_MANUAL"]["count"] == 1
    assert rep["ledger_trades"]["by_cause"]["SLIPPAGE_OR_SPREAD_GAP"]["count"] == 1
    assert rep["ledger_trades"]["by_cause"]["INSUFFICIENT_EVIDENCE"]["count"] == 1
    assert rep["summary"]["total_delta_r"] == round(sum(v["delta_r"] for v in rep["paper_alerts"]["by_cause"].values()), 4)

    # Full shadow report preserves legacy keys + adds first_divergence
    full = build_shadow_replay_report(journal_entries=[], paper_alerts=alerts, closed_trades=trades)
    assert "paper_alerts_replay" in full and "journal_habits" in full and "first_divergence" in full

    # API contract test (no-store headers + limit=200 passed)
    seen_limits = []
    monkeypatch.setattr(
        "agents.execution.signal_lifecycle.list_paper_alerts",
        lambda limit=50: seen_limits.append(limit) or {"alerts": alerts},
    )
    client = TestClient(app)
    r = client.get("/api/analytics/shadow-replay")
    assert r.status_code == 200
    assert "no-store" in r.headers.get("cache-control", "")
    assert seen_limits[0] == 200
    assert r.json()["first_divergence"]["summary"]["alerts_analyzed"] == 7

    # Backtest results still honestly return DATA_UNAVAILABLE when empty, or include run_card when present
    monkeypatch.setattr("api.routers.backtest.Path.exists", lambda self: False)
    monkeypatch.setattr("db.runtime_state.get_runtime_state", lambda k: None)
    r_bt_empty = client.get("/api/intelligence/backtest-results")
    assert r_bt_empty.status_code == 200 and r_bt_empty.json()["status"] == "DATA_UNAVAILABLE"

    monkeypatch.setattr(
        "db.runtime_state.get_runtime_state",
        lambda k: {"markets": {"CRYPTO_1h": {"bars": 500, "requested_tf": "1h", "effective_tf": "1h"}}, "overall": {"RAW_TL": {}}},
    )
    r_bt_ok = client.get("/api/intelligence/backtest-results")
    assert r_bt_ok.status_code == 200
    assert r_bt_ok.json()["run_card"]["schema_version"] == "run_card_v1"
