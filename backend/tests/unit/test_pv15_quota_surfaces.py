"""
tests/unit/test_pv15_quota_surfaces.py: PV-15 (13b, 13c).

Pins what the slimmed eo/quota_sentinel.py and the simplified Panel helpers
still give their callers:

  * GET /api/quota returns the snapshot (same per-key field names as before,
    one entry per configured key plus Perplexity) and no longer has a
    `rate_windows` section;
  * GET /api/usage/history keeps its {dates, providers, accounts} shape with a
    row per configured key and a Perplexity row;
  * api/task_runner._quota_summary still reads the ledger-event counters;
  * eo.panel._is_cooling_down reads the key balancer, and _sorted_by_quota
    returns its input in the order given.
"""
from datetime import date

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from api.deps import require_auth
from memory.bus import write as bus_write

FAKE_CAPS = {
    "PROD_GROQ_120B_KEY_1": {"provider": "groq"},
    "PROD_GEMINI_KEY_1": {"provider": "gemini"},
}
FIELDS = {"used", "quota", "pct", "unit", "unit_mismatch", "unmetered", "cooldown_until", "cooling_down"}


@pytest.fixture(autouse=True)
def _registry(monkeypatch):
    import eo.registry as registry_module

    monkeypatch.setattr(registry_module, "AGENT_CAPABILITIES", dict(FAKE_CAPS))


@pytest.fixture
def client():
    import api.routes.system as system_routes

    app = FastAPI()
    app.include_router(system_routes.router)
    app.dependency_overrides[require_auth] = lambda: "owner"
    return TestClient(app)


def test_api_quota_returns_the_snapshot_without_rate_windows(client):
    body = client.get("/api/quota").json()
    assert set(body) == set(FAKE_CAPS) | {"PERPLEXITY_API_KEY"}
    assert "rate_windows" not in body
    for entry in body.values():
        assert set(entry) == FIELDS


def test_api_quota_counts_todays_requests(client):
    bus_write(f"usage:groq:PROD_GROQ_120B_KEY_1:{date.today().isoformat()}", {"requests": 5, "tokens": 50})
    assert client.get("/api/quota").json()["PROD_GROQ_120B_KEY_1"]["used"] == 5


def test_usage_history_route_keeps_its_shape_and_has_a_perplexity_row(client):
    today = date.today().isoformat()
    bus_write(f"usage:perplexity:PERPLEXITY_API_KEY:{today}", {"requests": 2, "tokens": 0})
    body = client.get("/api/usage/history?days=1").json()
    assert set(body) == {"dates", "providers", "accounts"}
    assert set(body["accounts"]) == set(FAKE_CAPS) | {"PERPLEXITY_API_KEY"}
    assert body["accounts"]["PERPLEXITY_API_KEY"]["requests"] == [2]
    assert set(body["accounts"]["PROD_GROQ_120B_KEY_1"]) == {"provider", "tokens", "requests"}


def test_task_runner_summary_still_reads_the_ledger_event_counters():
    from api import task_runner

    bus_write("ledger_events:sess-15", {"wait": 2, "reroute": 1, "provider_failure": 3})
    summary = task_runner._quota_summary({"result": {"output": {"a": {"status": "ok"}}}}, "sess-15")
    assert summary["ledger_waits"] == 2
    assert summary["ledger_reroutes"] == 1
    assert summary["provider_failures"] == 3
    assert summary["roles_succeeded"] == 1


def test_panel_cooling_down_reads_the_key_balancer(monkeypatch):
    from eo import panel
    from utils import key_balancer

    monkeypatch.setattr(key_balancer, "is_blocked", lambda key: key == "BLOCKED")
    assert panel._is_cooling_down("BLOCKED", {}) is True
    assert panel._is_cooling_down("FREE", {"FREE": {"cooling_down": True}}) is False  # the snapshot is not consulted
    assert panel._is_cooling_down("FREE") is False


def test_panel_cooling_down_fails_toward_available(monkeypatch):
    from eo import panel
    from utils import key_balancer

    def _boom(key):
        raise RuntimeError("down")

    monkeypatch.setattr(key_balancer, "is_blocked", _boom)
    assert panel._is_cooling_down("ANY", {}) is False


def test_panel_sorted_by_quota_keeps_the_given_order():
    from eo import panel

    status = {"A": {"pct": 0.9}, "B": {"pct": 0.1}, "C": {"pct": 0.5}}
    candidates = ["A", "B", "C"]
    assert panel._sorted_by_quota(candidates, status) == ["A", "B", "C"]
    assert panel._sorted_by_quota(candidates, status) is not candidates
    assert panel._sorted_by_quota([], status) == []
