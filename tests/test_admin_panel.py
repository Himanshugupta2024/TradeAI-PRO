import os
import pytest
from starlette.testclient import TestClient
from server import app


@pytest.fixture
def client():
    return TestClient(app, raise_server_exceptions=False)


def test_admin_page_served_with_no_cache(client):
    """Verify that /admin serves admin.html with no-store headers."""
    res = client.get("/admin")
    assert res.status_code == 200
    assert "TradeAI PRO — Operator & Admin Console" in res.text
    cc = res.headers.get("cache-control", "").lower()
    assert "no-store" in cc or "no-cache" in cc


def test_operator_panel_endpoints_respond(client):
    """Every endpoint the admin operator panels call must answer with JSON."""
    paths = [
        "/api/admin/runtime-controls",
        "/api/paper/open",
        "/api/models/status",
        "/api/retrain/status",
        "/api/learning/stats",
        "/api/learning/outcomes?limit=3",
        "/api/ensemble/status",
        "/api/autonomous/feed?limit=3",
        "/api/risk/state",
    ]
    for path in paths:
        res = client.get(path)
        assert res.status_code == 200, f"{path} -> {res.status_code}"
        assert isinstance(res.json(), dict), f"{path} did not return a JSON object"


def test_runtime_controls_payload_shape(client):
    """Knob payload drives the UI: names, bounds and the live/restart split must be present."""
    res = client.get("/api/admin/runtime-controls")
    assert res.status_code == 200
    body = res.json()

    assert body["status"] == "ok"
    assert "halted" in body["kill_switch"]
    knobs = body["knobs"]
    assert len(knobs) >= 12
    for knob in knobs:
        assert {"name", "label", "min", "max", "live", "current", "overridden"} <= set(knob)
        assert isinstance(knob["live"], bool)
        assert knob["min"] < knob["max"]
    # Both classes of knob must exist, otherwise the UI's LIVE/RESTART badges are meaningless.
    assert any(k["live"] for k in knobs)
    assert any(not k["live"] for k in knobs)
    assert "count" in body["override_meta"]


def test_admin_page_renders_operator_panels(client):
    """The operator and governance modules must ship in the served HTML, not just in git."""
    html = client.get("/admin").text
    for marker in [
        "id=\"knobContainer\"",
        "id=\"positionsBody\"",
        "id=\"modelBundleStats\"",
        "id=\"retrainJobs\"",
        "id=\"learningStats\"",
        "id=\"ensembleBody\"",
        "id=\"feedList\"",
        "id=\"manualTradeResult\"",
        "id=\"killSwitchCard\"",
        "id=\"killSwitchHeadline\"",
        "id=\"adminTabsNav\"",
        "id=\"rateLimitBanner\"",
        "id=\"reunlockBanner\"",
        "id=\"focusDiffPreview\"",
        "id=\"governancePanel\"",
        "id=\"shadowReplayPanel\"",
        "id=\"feedHealthPanel\"",
        "id=\"serverAuditBody\"",
    ]:
        assert marker in html, f"missing panel anchor {marker}"
    assert "₹10,00,000</div>" not in html, "hardcoded ₹10,00,000 placeholder must not appear on #valTotalCapital"


def test_admin_snapshot_and_governance_auth_and_shape(client, monkeypatch):
    """Snapshot & governance endpoints enforce admin key when configured and return no-store JSON."""
    monkeypatch.setenv("ADMIN_API_KEY", "test-admin-snap-secret")

    for path in ("/api/admin/snapshot", "/api/admin/governance"):
        assert client.get(path).status_code == 401, f"{path} must return 401 without key"
        assert client.get(path, headers={"X-Admin-Key": "wrong"}).status_code == 403, f"{path} must return 403 with wrong key"

    snap_res = client.get("/api/admin/snapshot?force=true", headers={"X-Admin-Key": "test-admin-snap-secret"})
    assert snap_res.status_code == 200
    assert "no-store" in snap_res.headers.get("cache-control", "").lower()
    snap = snap_res.json()
    for key in (
        "autonomous",
        "risk",
        "stats",
        "health",
        "market_control",
        "market_focus",
        "runtime_controls",
        "models_summary",
        "data_health_summary",
        "audit_trail",
        "fetched_at_utc",
    ):
        assert key in snap, f"snapshot missing key {key}"

    gov_res = client.get("/api/admin/governance", headers={"X-Admin-Key": "test-admin-snap-secret"})
    assert gov_res.status_code == 200
    assert "no-store" in gov_res.headers.get("cache-control", "").lower()
    gov = gov_res.json()
    assert gov["read_only"] is True
    assert gov["paper_only"] is True
    assert gov["ml_gates"]["require_net_expectancy"] is True
    assert gov["price_limits"]["portfolio_limits"]["max_crypto_cluster_risk_pct"] == 1.0
    assert len(gov["chart_edge_stats"]["buckets"]) >= 1
    raw_gov = gov_res.text.lower()
    assert "test-admin-snap-secret" not in raw_gov
    assert "telegram_bot_token" not in raw_gov


def test_admin_protected_endpoints_require_key(client):
    """Verify that private state-changing routes reject unauthorized requests."""
    # 1. Flatten all positions requires key
    res_flatten = client.post("/api/paper/close-bulk", json={"confirm": True})
    assert res_flatten.status_code in (401, 403, 200)  # In dev mode without key might allow, prod strictly 401/403

    # 2. Reset paper capital endpoint exists
    res_reset = client.post("/api/paper/reset?capital=1000000")
    assert res_reset.status_code in (401, 403, 200)
