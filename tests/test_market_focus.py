"""
Tests for Market Focus & Asset Class Dynamic Control.
"""

import pytest
from starlette.testclient import TestClient
from server import app
from agents.execution import market_control as mc
from agents.execution.market_control import (
    get_market_focus_state,
    set_market_focus_state,
    get_market_control_state,
)


@pytest.fixture(autouse=True)
def isolate_market_focus_state():
    """Restore persisted focus/control rows and clear the 60s in-memory cache."""
    from db.runtime_state import get_runtime_state, set_runtime_state

    prev_focus = get_runtime_state(mc.FOCUS_STATE_KEY)
    prev_control = get_runtime_state(mc.STATE_KEY)
    mc._FOCUS_STATE_CACHE = {}
    mc._FOCUS_STATE_CACHE_TIME = 0.0
    try:
        yield
    finally:
        set_runtime_state(mc.FOCUS_STATE_KEY, prev_focus)
        set_runtime_state(mc.STATE_KEY, prev_control)
        mc._FOCUS_STATE_CACHE = {}
        mc._FOCUS_STATE_CACHE_TIME = 0.0


def test_market_focus_defaults():
    state = get_market_focus_state()
    assert isinstance(state, dict)
    assert state["active_focus"] in ("nse", "crypto", "forex", "all")
    assert "nse_enabled" in state
    assert "crypto_enabled" in state
    assert "forex_enabled" in state


def test_set_market_focus_transitions():
    # Test setting to crypto
    ok, msg, state = set_market_focus_state(
        active_focus="crypto",
        nse_enabled=False,
        crypto_enabled=True,
        forex_enabled=False,
        operator="test_operator",
    )
    assert ok is True
    assert state["active_focus"] == "crypto"
    assert state["crypto_enabled"] is True
    assert state["nse_enabled"] is False

    # Verify Section 6A synchronization
    mc_state = get_market_control_state()
    assert mc_state["crypto_forex_enabled"] is True

    # Test setting to nse
    ok, msg, state = set_market_focus_state(
        active_focus="nse",
        nse_enabled=True,
        crypto_enabled=False,
        forex_enabled=False,
        operator="test_operator",
    )
    assert ok is True
    assert state["active_focus"] == "nse"
    assert state["nse_enabled"] is True
    assert state["crypto_enabled"] is False

    # Verify Section 6A synchronization + audit log entry
    mc_state = get_market_control_state()
    assert mc_state["crypto_forex_enabled"] is False
    assert any(e.get("action") == "SYNC_FROM_MARKET_FOCUS" for e in (mc_state.get("audit_log") or []))

    # Test invalid focus value
    ok, msg, _ = set_market_focus_state(active_focus="invalid_market")
    assert ok is False
    assert "Invalid active_focus" in msg

    # Reset back to all
    ok, msg, state = set_market_focus_state(
        active_focus="all",
        nse_enabled=True,
        crypto_enabled=True,
        forex_enabled=True,
        operator="test_operator",
    )
    assert ok is True
    assert state["active_focus"] == "all"


def test_market_focus_routes(monkeypatch):
    client = TestClient(app)

    # 1. GET focus is public & fast
    resp = client.get("/api/market-control/focus")
    assert resp.status_code == 200
    data = resp.json()
    assert "active_focus" in data

    # 2. POST without credentials fails with 403 and structured error fields
    resp_unauth = client.post(
        "/api/market-control/focus",
        json={"active_focus": "crypto", "crypto_enabled": True},
    )
    assert resp_unauth.status_code == 403
    err_body = resp_unauth.json()
    assert err_body["code"] == "AUTH_REQUIRED"
    assert err_body["error"] == err_body["message"]
    assert err_body["detail"] == err_body["message"]

    # 3. POST with admin key succeeds
    monkeypatch.setenv("ADMIN_API_KEY", "operator_secret_123")
    resp_auth = client.post(
        "/api/market-control/focus",
        headers={"X-Admin-Key": "operator_secret_123"},
        json={
            "active_focus": "all",
            "nse_enabled": True,
            "crypto_enabled": True,
            "forex_enabled": True,
        },
    )
    assert resp_auth.status_code == 200
    res_data = resp_auth.json()
    assert res_data["success"] is True
    assert res_data["state"]["active_focus"] == "all"


def test_market_focus_two_asset_commodity_flag(monkeypatch):
    ok, msg, st = set_market_focus_state(
        active_focus="all",
        nse_enabled=False,
        crypto_enabled=True,
        forex_enabled=True,
        commodity_enabled=False,
        operator="test_operator",
    )
    assert ok is True
    assert st["active_focus"] == "all"
    assert st["nse_enabled"] is False
    assert st["crypto_enabled"] is True
    assert st["forex_enabled"] is True
    assert st["commodity_enabled"] is False

    # Legacy DB payload missing commodity_enabled defaults safely to True
    from agents.execution import market_control as mc
    mc._FOCUS_STATE_CACHE = None
    mc._FOCUS_STATE_CACHE_TIME = 0.0
    monkeypatch.setattr("db.runtime_state.get_runtime_state", lambda k: {"active_focus": "all", "nse_enabled": False, "crypto_enabled": True, "forex_enabled": True})
    legacy = get_market_focus_state()
    assert legacy["commodity_enabled"] is True
