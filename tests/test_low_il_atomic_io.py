"""Unit tests for Low-IL fast-fail atomic I/O, LOG_DIR/SHADOW env overrides, and NSE auth-retry order."""
from __future__ import annotations

import json
import os
import sqlite3
from unittest.mock import patch

import pandas as pd
import pytest

from agents.analytics import gate_ablation
from agents.execution.paper_trading import PaperTradingEngine
from agents.market_intelligence import nse_fetcher
from utils import atomic_io


def test_atomic_write_json_roundtrip_and_cleanup_on_error(tmp_path):
    target = tmp_path / "nested" / "sample.json"
    atomic_io.atomic_write_json(target, {"ok": True, "sym": "BTC/USDT"}, indent=2)
    assert json.loads(target.read_text(encoding="utf-8")) == {"ok": True, "sym": "BTC/USDT"}
    assert list(target.parent.glob("*.tmp")) == []

    bad_target = tmp_path / "nested" / "bad.json"
    with pytest.raises(TypeError):
        atomic_io.atomic_write_json(bad_target, {"bad": object()})
    assert not bad_target.exists()
    assert list(bad_target.parent.glob("*.tmp")) == []


def test_atomic_write_json_fails_fast_on_permission_error(tmp_path):
    target = tmp_path / "blocked.json"
    calls = 0

    def _deny(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        raise PermissionError(13, "Permission denied")

    with patch.object(atomic_io.os, "open", side_effect=_deny):
        with pytest.raises(PermissionError):
            atomic_io.atomic_write_json(target, {"x": 1})

    assert calls == 1, "PermissionError must fail immediately without TMP_MAX retry loop"


def test_atomic_write_json_retries_file_exists_bounded(tmp_path):
    target = tmp_path / "collide.json"
    real_open = os.open
    attempts = 0

    def _collide_once(path, flags, mode=0o777):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise FileExistsError("collision")
        return real_open(path, flags, mode)

    with patch.object(atomic_io.os, "open", side_effect=_collide_once):
        atomic_io.atomic_write_json(target, {"retried": True})

    assert attempts == 2
    assert json.loads(target.read_text(encoding="utf-8")) == {"retried": True}

    always_calls = 0

    def _always_exists(*_args, **_kwargs):
        nonlocal always_calls
        always_calls += 1
        raise FileExistsError("always collides")

    with patch.object(atomic_io.os, "open", side_effect=_always_exists):
        with pytest.raises(FileExistsError):
            atomic_io.atomic_write_json(tmp_path / "never.json", {"x": 1})

    assert always_calls == 8


def test_paper_trading_honors_log_dir_and_defaults_to_logs(tmp_path, monkeypatch):
    monkeypatch.setenv("LOG_DIR", str(tmp_path / "custom_logs"))
    eng = PaperTradingEngine(initial_capital=50_000.0, account_id="unit_logdir_test")
    assert eng.log_file == os.path.join(str(tmp_path / "custom_logs"), "paper_trades_unit_logdir_test.json")

    monkeypatch.delenv("LOG_DIR", raising=False)
    eng_default = PaperTradingEngine(initial_capital=50_000.0, account_id="unit_default_test")
    assert eng_default.log_file == os.path.join("logs", "paper_trades_unit_default_test.json")


def test_paper_trading_save_skips_permission_error_fast(tmp_path, monkeypatch):
    monkeypatch.setenv("LOG_DIR", str(tmp_path / "ro_logs"))
    eng = PaperTradingEngine(initial_capital=50_000.0, account_id="unit_perm_test")
    with patch.object(atomic_io.os, "open", side_effect=PermissionError(13, "denied")) as mock_open:
        eng._save()
    assert mock_open.call_count == 1


def test_gate_ablation_shadow_file_env_override_and_state_key(tmp_path, monkeypatch):
    env_shadow = str(tmp_path / "env_shadow.json")
    monkeypatch.setenv("SHADOW_BLOCKED_TRADES_FILE", env_shadow)
    t_env = gate_ablation.GateAblationTracker()
    assert t_env.storage_file == os.path.abspath(env_shadow)
    assert t_env.state_key == gate_ablation.STATE_KEY

    explicit = str(tmp_path / "explicit_shadow.json")
    t_explicit = gate_ablation.GateAblationTracker(storage_file=explicit)
    assert t_explicit.storage_file == os.path.abspath(explicit)
    assert t_explicit.state_key == f"gate_ablation:{os.path.abspath(explicit)}"

    monkeypatch.delenv("SHADOW_BLOCKED_TRADES_FILE", raising=False)
    t_default = gate_ablation.GateAblationTracker()
    assert t_default.storage_file == os.path.abspath(gate_ablation._SHADOW_FILE)
    assert t_default.state_key == gate_ablation.STATE_KEY


def test_nse_fetcher_v8_fallback_runs_for_sqlite_error_but_not_value_error():
    sample_df = pd.DataFrame(
        {"Open": [10.0], "High": [11.0], "Low": [9.0], "Close": [10.5], "Volume": [100]},
        index=pd.DatetimeIndex([pd.Timestamp("2026-12-27", tz="UTC")]),
    )

    class _SqliteBoom:
        def __init__(self, _ticker):
            pass

        def history(self, **_kwargs):
            raise sqlite3.OperationalError("attempt to write a readonly database")

    class _ValueBoom:
        def __init__(self, _ticker):
            pass

        def history(self, **_kwargs):
            raise ValueError("some unrelated failure")

    with patch.object(nse_fetcher.yf, "Ticker", _SqliteBoom), \
         patch.object(nse_fetcher, "_fetch_yahoo_chart_v8_df", return_value=sample_df) as mock_v8, \
         patch.object(nse_fetcher, "_reset_yahoo_session") as mock_reset:
        df = nse_fetcher._fetch_history_with_timeout("TCS.NS", period="5d", interval="5m", timeout_sec=5)
    assert not df.empty
    mock_v8.assert_called_once()
    mock_reset.assert_not_called()

    with patch.object(nse_fetcher.yf, "Ticker", _ValueBoom), \
         patch.object(nse_fetcher, "_fetch_yahoo_chart_v8_df", return_value=sample_df) as mock_v8, \
         patch.object(nse_fetcher, "_reset_yahoo_session") as mock_reset:
        with pytest.raises(ValueError):
            nse_fetcher._fetch_history_with_timeout("TCS.NS", period="5d", interval="5m", timeout_sec=5)
    mock_v8.assert_not_called()
    mock_reset.assert_not_called()


def test_nse_fetcher_auth_error_retries_before_v8_fallback():
    sample_df = pd.DataFrame(
        {"Open": [100.0], "High": [101.0], "Low": [99.0], "Close": [100.5], "Volume": [1000]},
        index=pd.DatetimeIndex([pd.Timestamp("2026-12-27", tz="UTC")]),
    )

    class _AuthOnce:
        calls = 0

        def __init__(self, _ticker):
            pass

        def history(self, **_kwargs):
            _AuthOnce.calls += 1
            if _AuthOnce.calls == 1:
                raise RuntimeError("HTTP Error 401: Invalid Crumb")
            return sample_df

    with patch.object(nse_fetcher.yf, "Ticker", _AuthOnce), \
         patch.object(nse_fetcher, "_reset_yahoo_session", return_value=True) as mock_reset, \
         patch.object(nse_fetcher, "_fetch_yahoo_chart_v8_df", return_value=sample_df) as mock_v8:
        df = nse_fetcher._fetch_history_with_timeout("TCS.NS", period="5d", interval="5m", timeout_sec=5)

    assert not df.empty
    mock_reset.assert_called_once()
    assert _AuthOnce.calls == 2
    mock_v8.assert_not_called()
