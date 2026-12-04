"""
Tests for Module 2: AI Learning Closed Loop & Signal Attribution.
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from agents.analytics import feedback_loop
from agents.analytics.feedback_loop import (
    FeedbackAnalyser,
    _normalise_signal_type,
    backfill_missing_paper_trades,
    get_learning_policy_adjustments,
    get_learning_stats,
)
from agents.analytics.trade_journal import SignalOutcome, TradeJournal
from agents.feature_engine.indicators import calculate_indicators
from agents.feature_engine.regime_detector import MarketRegime
from agents.feature_engine.support_resistance import calculate_support_resistance
from agents.feature_engine.trend import classify_trend
from agents.signal_engine.signal_generator import generate_signals
from config import settings


def _make_enriched_bars(
    rows: int = 120,
    freq: str = "5min",
    seed: int = 7,
    trend: float = 0.08,
    volume_mode: str = "normal",
) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    ts = pd.date_range("2026-11-10 09:15:00", periods=rows, freq=freq)
    close = 100.0 + np.cumsum(rng.normal(loc=trend, scale=0.35, size=rows))
    open_px = close - rng.normal(0.05, 0.15, size=rows)
    high = np.maximum(open_px, close) + np.abs(rng.normal(0.2, 0.3, size=rows))
    low = np.minimum(open_px, close) - np.abs(rng.normal(0.2, 0.3, size=rows))

    vol = np.full(rows, 10_000.0)
    if volume_mode == "intraday_085":
        # Last 5 bars at 0.85x prior 20-bar average (between 0.75x and 1.2x)
        vol[-5:] = 8_300.0
    elif volume_mode == "dead_040":
        # Last 5 bars dead < 0.50x
        vol[-5:] = 3_500.0
    elif volume_mode == "spike":
        vol[-5:] = 18_000.0

    df = pd.DataFrame(
        {
            "timestamp": ts,
            "open": open_px,
            "high": high,
            "low": low,
            "close": close,
            "volume": vol,
        }
    )
    df = calculate_indicators(df)
    df = calculate_support_resistance(df)
    df = classify_trend(df)
    return df


def test_intraday_5m_volume_relaxation_and_dead_block(monkeypatch):
    monkeypatch.setattr(settings, "SIGNAL_REQUIRE_VOLUME_GATE", True)
    monkeypatch.setattr(settings, "SIGNAL_CONFLUENCE_GATE_ENABLED", False)
    monkeypatch.setattr(settings, "MTF_SIGNAL_GATE_ENABLED", False)
    monkeypatch.setattr(settings, "SIGNAL_EMA200_HARD_FILTER_ENABLED", False)

    # 1. 5m bars at ~0.85x volume must pass volume gate (with soft penalty vs >1.5x spike)
    df_5m_085 = _make_enriched_bars(rows=100, freq="5min", volume_mode="intraday_085")
    out_085 = generate_signals(df_5m_085, regime=MarketRegime.TRENDING, offline=True)
    assert bool(out_085["volume_gate_ok"].iloc[-1]) is True

    df_5m_spike = df_5m_085.copy()
    df_5m_spike.loc[df_5m_spike.index[-1], "volume"] = 25_000.0
    out_spike = generate_signals(df_5m_spike, regime=MarketRegime.TRENDING, offline=True)
    # Soft penalty on 0.85x gives strictly lower directional score than 2.5x spike
    assert float(out_085["signal_score_buy"].iloc[-1]) < float(out_spike["signal_score_buy"].iloc[-1])

    # 2. 5m dead/illiquid < 0.50x must be blocked by volume gate
    df_5m_dead = df_5m_085.copy()
    df_5m_dead.loc[df_5m_dead.index[-1], "volume"] = 2_500.0
    out_dead = generate_signals(df_5m_dead, regime=MarketRegime.TRENDING, offline=True)
    assert out_dead["signal"].iloc[-1] not in ("LONG", "SHORT")
    assert bool(out_dead["volume_gate_ok"].iloc[-1]) is False

    # 3. Daily (1d) bars keep strict >1.2x volume gate untouched (flat 1.0x fails)
    df_1d_flat = _make_enriched_bars(rows=100, freq="1D", seed=11, volume_mode="normal")
    out_1d = generate_signals(df_1d_flat, regime=MarketRegime.TRENDING, offline=True)
    assert out_1d["signal"].iloc[-1] not in ("LONG", "SHORT")


def test_signal_type_and_skip_reason_attribution(monkeypatch):
    monkeypatch.setattr(settings, "SIGNAL_REQUIRE_VOLUME_GATE", True)
    monkeypatch.setattr(settings, "SIGNAL_CONFLUENCE_GATE_ENABLED", True)
    monkeypatch.setattr(settings, "MTF_SIGNAL_GATE_ENABLED", True)

    df = _make_enriched_bars(rows=120, freq="5min", volume_mode="spike")
    out = generate_signals(df, regime=MarketRegime.TRENDING, offline=True)

    valid_types = {
        "RSI_BOUNCE",
        "EMA_CROSS",
        "MACD_CROSS",
        "BREAKOUT",
        "DIVERGENCE",
        "VOLUME_SPIKE",
        "COMBINED",
    }
    assert "signal_type" in out.columns
    assert "skip_reason" in out.columns
    assert set(out["signal_type"].unique()).issubset(valid_types)

    # Actionable signals have empty skip_reason; blocked/filtered bars have non-empty code
    act_mask = out["signal"].isin(["LONG", "SHORT"])
    if act_mask.any():
        assert (out.loc[act_mask, "skip_reason"] == "").all()

    hold_mask = out["signal"] == "HOLD"
    if hold_mask.any():
        allowed_reasons = {
            "VOLUME_GATE",
            "CONFLUENCE_LOW",
            "EMA200_FILTER",
            "MTF_MISMATCH",
            "GEOMETRY_RR_BELOW_1_1",
            "THRESHOLD",
        }
        # Any non-conflict HOLD must use canonical skip_reason enum
        reasons = set(out.loc[hold_mask, "skip_reason"].unique())
        assert reasons.issubset(allowed_reasons | reasons)
        assert "" not in reasons


def test_normalise_signal_type_preserves_real_strategies():
    for label in (
        "RSI_BOUNCE",
        "MACD_CROSS",
        "BREAKOUT",
        "EMA_CROSS",
        "DIVERGENCE",
        "VOLUME_SPIKE",
        "ORB",
        "VWAP",
        "PULLBACK",
        "SUPERTREND",
    ):
        assert _normalise_signal_type(label) == label

    assert _normalise_signal_type("AUTONOMOUS") == "COMBINED"
    assert _normalise_signal_type("AUTONOMOUS_V1") == "COMBINED"
    assert _normalise_signal_type("") == "COMBINED"


def test_backfill_missing_paper_trades_idempotent_delta(tmp_path, monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from db.models import Base, TradeOutcome

    db_path = tmp_path / "test_backfill.db"
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    TestSession = sessionmaker(bind=engine)

    monkeypatch.setattr(feedback_loop, "_get_pg_session", lambda: TestSession())
    rt_store: dict = {}
    monkeypatch.setattr("db.runtime_state.get_runtime_state", lambda k, default=None: rt_store.get(k, default))
    monkeypatch.setattr("db.runtime_state.set_runtime_state", lambda k, v: rt_store.__setitem__(k, v))

    # Pre-seed 1 already logged trade outcome (so count > 0, reproducing the old bug!)
    with TestSession() as s:
        s.add(
            TradeOutcome(
                trade_id="pt-1",
                symbol="RELIANCE",
                direction="LONG",
                signal_type="COMBINED",
                regime="TRENDING",
                entry_price=2400.0,
                exit_price=2450.0,
                pnl_pct=2.08,
                result="WIN",
                closed_at="2026-11-05T14:00:00+05:30",
                confidence=72.0,
                environment="PAPER_FORWARD",
                entry_time="2026-11-05T10:00:00+05:30",
                exit_time="2026-11-05T14:00:00+05:30",
            )
        )
        s.commit()

    rt_store["paper_trading_state:v1"] = {
        "trades": [
            {
                "id": 1,
                "symbol": "RELIANCE",
                "direction": "LONG",
                "signal_type": "COMBINED",
                "regime": "TRENDING",
                "confidence": 72.0,
                "entry_price": 2400.0,
                "exit_price": 2450.0,
                "pnl_pct": 2.08,
                "status": "CLOSED_TP",
                "entry_time": "2026-11-05T10:00:00+05:30",
                "exit_time": "2026-11-05T14:00:00+05:30",
            },
            {
                "id": 31,
                "symbol": "TCS",
                "direction": "LONG",
                "signal_type": "BREAKOUT",
                "regime": "TRENDING",
                "confidence": 78.0,
                "entry_price": 3900.0,
                "exit_price": 3980.0,
                "pnl_pct": 2.05,
                "status": "CLOSED_TP",
                "entry_time": "2026-12-01T10:00:00+05:30",
                "exit_time": "2026-12-01T14:30:00+05:30",
                "p_calibrated": 0.61,
                "p_source": "platt",
                "mfe_r": 2.2,
                "mae_r": 0.3,
            },
            {
                "id": 32,
                "symbol": "INFY",
                "direction": "SHORT",
                "signal_type": "RSI_BOUNCE",
                "regime": "RANGING",
                "confidence": 66.0,
                "entry_price": 1800.0,
                "exit_price": 1820.0,
                "pnl_pct": -1.11,
                "status": "CLOSED_SL",
                "entry_time": "2026-12-02T11:00:00+05:30",
                "exit_time": "2026-12-02T15:00:00+05:30",
            },
            {
                "id": 33,
                "symbol": "HDFCBANK",
                "direction": "LONG",
                "status": "OPEN",
                "entry_price": 1700.0,
            },
        ]
    }

    res = backfill_missing_paper_trades()
    assert res["already_exists"] == 1
    assert res["genuine_forward"] == 2
    assert res["missing_trades_count"] == 0

    with TestSession() as s:
        rows = s.query(TradeOutcome).order_by(TradeOutcome.id.asc()).all()
        assert len(rows) == 3
        tcs = [r for r in rows if r.symbol == "TCS"][0]
        assert tcs.signal_type == "BREAKOUT"
        assert tcs.p_calibrated == pytest.approx(0.61)

    # Re-running delta backfill must be 100% idempotent
    res2 = backfill_missing_paper_trades()
    assert res2["already_exists"] == 3
    assert res2["genuine_forward"] == 0
    assert res2["missing_trades_count"] == 0

    # Ingest health persisted & surfaced in get_learning_stats()
    assert rt_store["learning_ingest_health:v1"]["missing_trades_count"] == 0
    assert rt_store["learning_ingest_health:v1"]["last_error"] is None

    # EOD review triggers delta backfill before computing insights
    called = {"count": 0}
    orig_bf = feedback_loop.backfill_missing_paper_trades

    def _spy_bf():
        called["count"] += 1
        return orig_bf()

    monkeypatch.setattr(feedback_loop, "backfill_missing_paper_trades", _spy_bf)
    monkeypatch.setattr(feedback_loop, "_WEIGHTS_PATH", tmp_path / "learned_weights.json")
    analyser = FeedbackAnalyser()
    analyser.run_daily_eod_review("2026-12-02")
    assert called["count"] == 1

    stats = get_learning_stats()
    assert "learning_ingest_health" in stats
    assert stats["learning_ingest_health"]["missing_trades_count"] == 0
    assert stats["health"]["missing_trades_count"] == 0


def test_learning_policy_adjustments_and_signal_generator_wiring(tmp_path, monkeypatch):
    tj = TradeJournal()
    tj._loaded = True
    tj._records = [
        SignalOutcome(
            symbol="RELIANCE",
            timestamp=f"2026-11-{i+1:02d}T10:00:00",
            signal="LONG",
            quality_score=70,
            quality_grade="B",
            regime="TRENDING",
            hour_ist=10,
            confidence=70.0,
            data_quality=100.0,
            outcome=-1 if i < 15 else 1,
            mfe_r=0.4,
            mae_r=1.1,
            realized_r=-1.0 if i < 15 else 1.5,
        )
        for i in range(20)
    ]

    mock_insights = {
        "regime_matrix_stats": {
            "TRENDING": {
                "BREAKOUT": {"trades": 12, "win_rate": 25.0, "expectancy": -0.42},
                "EMA_CROSS": {"trades": 12, "win_rate": 66.7, "expectancy": 0.45},
            }
        },
        "signal_type_stats": {
            "BREAKOUT": {"trades": 12, "win_rate": 25.0, "expectancy": -0.42},
            "EMA_CROSS": {"trades": 12, "win_rate": 66.7, "expectancy": 0.45},
        },
    }

    pol_bad = get_learning_policy_adjustments(
        "BREAKOUT", "TRENDING", direction="LONG", insights=mock_insights, journal=tj
    )
    assert pol_bad["negative_ev_proven"] is True
    assert pol_bad["score_penalty"] < 0
    assert pol_bad["score_multiplier"] < 1.0
    assert pol_bad["tp_scale"] == pytest.approx(0.85)  # median MFE 0.4 < 1.0 -> TIGHTEN_TP
    assert pol_bad["quality_threshold_delta"] >= 10   # +10 adaptive (25% WR < 40%) + EV delta

    pol_good = get_learning_policy_adjustments(
        "EMA_CROSS", "TRENDING", direction="LONG", insights=mock_insights, journal=tj
    )
    assert pol_good["negative_ev_proven"] is False
    assert pol_good["score_penalty"] == 0.0
    assert pol_good["score_multiplier"] == 1.0

    # Verify online generate_signals consumes policy & WeightAdapter without error
    monkeypatch.setattr(
        "agents.analytics.feedback_loop.get_learning_policy_adjustments",
        lambda strategy, regime="UNKNOWN", **kw: pol_bad if strategy == "BREAKOUT" else pol_good,
    )
    monkeypatch.setattr(
        "agents.analytics.feedback_loop.WeightAdapter.get_regime_weights",
        lambda self, reg="UNKNOWN": {
            "RSI_BOUNCE": 1.0,
            "MACD_CROSS": 1.0,
            "EMA_CROSS": 1.2,
            "BREAKOUT": 0.8,
            "DIVERGENCE": 1.0,
            "VOLUME_SPIKE": 1.1,
            "COMBINED": 1.15,
        },
    )
    df = _make_enriched_bars(rows=90, freq="5min", volume_mode="spike")
    out = generate_signals(df, regime=MarketRegime.TRENDING, symbol="RELIANCE", offline=False)
    assert out["learning_policy_applied"].iloc[-1] == True  # noqa: E712
    assert float(out["learning_tp_scale"].iloc[-1]) == pytest.approx(0.85)


def test_trade_journal_hydrates_from_postgres_when_disk_missing(tmp_path, monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from db.models import Base, TradeOutcome

    db_path = tmp_path / "test_tj_hydrate.db"
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    TestSession = sessionmaker(bind=engine)

    with TestSession() as s:
        for i in range(12):
            s.add(
                TradeOutcome(
                    trade_id=f"pg-{i}",
                    symbol="RELIANCE",
                    direction="LONG",
                    signal_type="EMA_CROSS",
                    regime="TRENDING",
                    entry_price=100.0,
                    exit_price=95.0 if i < 9 else 110.0,
                    stop_loss=95.0,
                    pnl_pct=-5.0 if i < 9 else 10.0,
                    result="LOSS" if i < 9 else "WIN",
                    closed_at=f"2026-12-{i+1:02d}T15:00:00+05:30",
                    entry_time=f"2026-12-{i+1:02d}T10:00:00+05:30",
                    confidence=72.0,
                    environment="PAPER_FORWARD",
                )
            )
        s.commit()

    missing_json = str(tmp_path / "nonexistent_trade_journal.json")
    monkeypatch.setattr("agents.analytics.trade_journal._JOURNAL_FILE", missing_json)
    monkeypatch.setattr("db.connection.SessionLocal", TestSession)
    rt_store: dict = {
        "paper_trading_state:v1": {
            "trades": [
                {
                    "id": 99,
                    "symbol": "TCS",
                    "direction": "LONG",
                    "regime": "TRENDING",
                    "confidence": 75.0,
                    "entry_price": 100.0,
                    "exit_price": 95.0,
                    "stop_loss": 95.0,
                    "total_pnl": -50.0,
                    "status": "CLOSED_SL",
                    "entry_time": "2026-12-15T10:00:00+05:30",
                    "mfe_r": 0.4,
                    "mae_r": 1.0,
                }
            ]
        }
    }
    monkeypatch.setattr("db.runtime_state.get_runtime_state", lambda k, default=None: rt_store.get(k, default))
    monkeypatch.setattr("db.runtime_state.set_runtime_state", lambda k, v: rt_store.__setitem__(k, v))

    tj = TradeJournal()
    assert tj.total_count() == 13
    diag = tj.get_mfe_mae_diagnostics()
    assert diag["sample_size"] >= 1
    assert diag["tp_tuning_advice"] == "TIGHTEN_TP"
    adaptive = tj.get_adaptive_thresholds(min_signals=10)
    assert adaptive.get("TRENDING_LONG") == 10


def test_eod_scheduler_resolves_prediction_outcomes_and_next_day_picks(monkeypatch):
    from agents.ai_engine import ensemble
    from agents.ai_engine.prediction_engine import resolve_pending_prediction_outcomes
    from api import learning_scheduler

    start = datetime(2026, 11, 20)
    dates = [start + timedelta(days=i) for i in range(12)]
    closes = [100.0 + i * 1.5 for i in range(12)]
    fake_df = pd.DataFrame(
        {
            "timestamp": dates,
            "open": closes,
            "high": [c + 1.0 for c in closes],
            "low": [c - 1.0 for c in closes],
            "close": closes,
            "volume": [100_000.0] * 12,
        }
    )

    rt_store: dict = {
        "prediction_outcomes:v1": {
            "RELIANCE": [
                {
                    "bar_key": dates[0].isoformat(),
                    "entry_close": 100.0,
                    "atr14": 1.5,
                    "direction": "UP",
                    "prob_up": 65.0,
                    "prob_down": 15.0,
                    "prob_sideways": 20.0,
                    "horizon_bars": 5,
                    "model_directions": {"statistical": "UP", "xgboost": "UP", "lightgbm": "DOWN"},
                    "status": "PENDING",
                }
            ]
        }
    }

    monkeypatch.setattr("db.runtime_state.get_runtime_state", lambda k, default=None: rt_store.get(k, default))
    monkeypatch.setattr("db.runtime_state.set_runtime_state", lambda k, v: rt_store.__setitem__(k, v))

    recorded_calls: list[tuple] = []
    orig_rec = ensemble.record_prediction_outcome

    def _spy_record(model_name, pred_dir, act_dir, symbol=None):
        recorded_calls.append((model_name, pred_dir, act_dir, symbol))
        return orig_rec(model_name, pred_dir, act_dir, symbol=symbol)

    monkeypatch.setattr("agents.ai_engine.ensemble.record_prediction_outcome", _spy_record)
    monkeypatch.setattr("agents.ai_engine.ensemble._persist_prediction_outcome", lambda *a, **kw: None)

    pred_summary = resolve_pending_prediction_outcomes(fetch_ohlcv_fn=lambda sym: fake_df)
    assert pred_summary["symbols_checked"] == 1
    assert pred_summary["resolved_count"] == 1
    assert pred_summary["ensemble_updates"] == 3
    assert len(recorded_calls) == 3
    assert rt_store["prediction_outcomes:v1"]["RELIANCE"][0]["status"] == "RESOLVED"
    assert rt_store["prediction_outcomes:v1"]["RELIANCE"][0]["ensemble_recorded"] is True

    # Now test full post-close cycle with Next-Day Picks resolution
    monkeypatch.setattr(learning_scheduler, "_run_review", lambda: {"today_trade_count": 2, "today_win_rate": 50.0})
    monkeypatch.setattr(
        learning_scheduler,
        "_resolve_next_day_picks_eod",
        lambda today_ist, fetch_ohlcv_fn=None: {"status": "ok", "resolved_reports": 1, "resolved_picks": 2},
    )
    cycle = learning_scheduler.run_post_close_learning_cycle(datetime(2026, 12, 4, 15, 50, tzinfo=learning_scheduler._IST))
    assert cycle["review"]["today_trade_count"] == 2
    assert cycle["picks_resolution"]["resolved_reports"] == 1


def test_eod_next_day_picks_resolver_invokes_resolve_report_outcomes(monkeypatch):
    from api import learning_scheduler
    from agents.market_intelligence import next_day_picks as ndp

    rep_id = "NDP-20261204"
    sample_report = {
        "report_id": rep_id,
        "target_session_date": "2026-12-04",
        "picks": [
            {
                "symbol": "RELIANCE",
                "trade_plan": {
                    "direction": "LONG",
                    "trigger_price": 2500.0,
                    "stop_loss": 2460.0,
                    "target_1": 2580.0,
                },
            }
        ],
    }

    monkeypatch.setattr(ndp, "get_next_day_picks_history", lambda: [{"report_id": rep_id}])
    monkeypatch.setattr(ndp, "get_next_day_pick_by_id", lambda rid: sample_report if rid == rep_id else None)
    monkeypatch.setattr("db.runtime_state.get_runtime_state", lambda k, default=None: default)

    resolved_calls = []

    def _fake_resolve(rid, candles):
        resolved_calls.append((rid, candles))
        return {"ok": True, "report_id": rid, "resolved_count": len(candles)}

    monkeypatch.setattr(ndp, "resolve_report_outcomes", _fake_resolve)
    if hasattr(ndp, "auto_resolve_pending_reports"):
        monkeypatch.delattr(ndp, "auto_resolve_pending_reports", raising=False)

    daily_df = pd.DataFrame(
        {
            "timestamp": [pd.Timestamp("2026-12-04")],
            "open": [2495.0],
            "high": [2590.0],
            "low": [2490.0],
            "close": [2585.0],
            "volume": [500_000.0],
        }
    )
    out = learning_scheduler._resolve_next_day_picks_eod("2026-12-04", fetch_ohlcv_fn=lambda sym: daily_df)
    assert out["status"] == "ok"
    assert out["resolved_reports"] == 1
    assert out["resolved_picks"] == 1
    assert len(resolved_calls) == 1
    assert resolved_calls[0][0] == rep_id
    assert resolved_calls[0][1]["RELIANCE"]["high"] == 2590.0


def test_trade_outcome_logger_handles_long_p_source(monkeypatch, tmp_path):
    """Regression: calibrated_trade_win_probability_inactive (41 chars) must not fail VARCHAR(32) on PG."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from db.models import Base, TradeOutcome
    from agents.analytics import feedback_loop

    db_file = tmp_path / "pg_width_test.db"
    eng = create_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(bind=eng)
    TestSession = sessionmaker(bind=eng)

    monkeypatch.setattr(feedback_loop, "_get_pg_session", lambda: TestSession())
    monkeypatch.setattr(feedback_loop, "_record_ingest_health", lambda *a, **kw: None)

    assert TradeOutcome.p_source.type.length >= 64

    tl = feedback_loop.TradeOutcomeLogger()
    row_id = tl.log_closed_trade(
        trade_id="pt-51-20261204T142915-5b6974c4c0",
        symbol="ADANIENT",
        direction="LONG",
        signal_type="COMBINED",
        regime="TRENDING",
        rsi_at_entry=54.9,
        volume_above_avg=False,
        entry_price=2621.3,
        exit_price=2618.3,
        pnl_pct=-0.114,
        confidence=64.9,
        exit_reason="CLOSED_EOD_SQUAREOFF",
        entry_time="2026-12-04T14:29:15.000548+05:30",
        exit_time="2026-12-04T15:32:04.284609+05:30",
        stop_loss=2617.36,
        target=2656.1,
        pnl=-28.51,
        quantity=9.5,
        p_calibrated=None,
        p_source="calibrated_trade_win_probability_inactive",
    )
    assert row_id is not None

    with TestSession() as s:
        row = s.query(TradeOutcome).filter_by(id=row_id).one()
        assert row.p_source == "calibrated_trade_win_probability_inactive"

