"""
tests/unit/test_pv16_key_balancer_stats_route.py: PV-16.

GET /api/system/key-balancer-stats returns the key balancer's live snapshot, the
effort counters and the two ledger-event counters, behind the same login as the
other /api/system/*-stats routes, and never a key value (key NAMES only).
"""
import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from api.deps import require_auth
from eo import model_catalog as mc
from eo import run_settings
from utils import key_balancer as kb

SECRET = "sk-PV16-SECRET-do-not-leak-0123456789"
KEY_NAME = "PROD_GROQ_120B_KEY_1"


@pytest.fixture
def app():
    import api.routes.system as system_routes

    app = FastAPI()
    app.include_router(system_routes.router)
    return app


@pytest.fixture
def client(app):
    app.dependency_overrides[require_auth] = lambda: "owner"
    return TestClient(app)


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    monkeypatch.delenv(mc.USE_DEV_KEYS_ENV, raising=False)
    monkeypatch.setenv(KEY_NAME, SECRET)
    kb.reset_balancer()
    run_settings.reset_counts()
    yield
    kb.reset_balancer()
    run_settings.reset_counts()


def test_the_route_requires_the_login(app):
    assert TestClient(app).get("/api/system/key-balancer-stats").status_code == 401


def test_the_shape(client):
    body = client.get("/api/system/key-balancer-stats").json()
    assert set(body) == {"balancer", "effort_calls", "ledger_events"}
    assert set(body["balancer"]) == {"settings", "pools"}
    assert isinstance(body["balancer"]["settings"], dict)
    assert set(body["balancer"]["pools"]) == set(mc.POOLS)
    assert set(body["ledger_events"]) == {"reroute", "wait"}
    assert all(isinstance(n, int) for n in body["ledger_events"].values())
    assert body["effort_calls"] == {}


def test_a_configured_key_shows_its_live_numbers_by_name(client):
    lease = kb.acquire("groq-120b", (100, 50), max_wait_s=0.0)
    keys = client.get("/api/system/key-balancer-stats").json()["balancer"]["pools"]["groq-120b"]["keys"]
    assert list(keys) == [KEY_NAME]
    assert keys[KEY_NAME]["in_flight"] == 1
    kb.release(lease, actual_tokens=(100, 50), outcome="ok")
    keys = client.get("/api/system/key-balancer-stats").json()["balancer"]["pools"]["groq-120b"]["keys"]
    assert keys[KEY_NAME]["in_flight"] == 0
    assert keys[KEY_NAME]["requests_60s"] == 1
    assert keys[KEY_NAME]["tokens_60s"] == 150
    for field in ("concurrency_limit", "rate_limited_count", "avg_wait_s", "blocked", "unhealthy"):
        assert field in keys[KEY_NAME]


def test_effort_counts_are_mode_slash_level(client):
    run_settings.count_call("fast", "low")
    run_settings.count_call("fast", "low")
    run_settings.count_call("beast", "high")
    assert client.get("/api/system/key-balancer-stats").json()["effort_calls"] == {"beast/high": 1, "fast/low": 2}


def test_the_ledger_events_are_only_reroute_and_wait(client, monkeypatch):
    import api.routes.system as system_routes

    monkeypatch.setattr(system_routes, "get_ledger_event_stats",
                        lambda: {"wait": 3, "reroute": 7, "provider_failure": 9, "reroute_rate": 0.7})
    assert client.get("/api/system/key-balancer-stats").json()["ledger_events"] == {"reroute": 7, "wait": 3}


def test_the_response_contains_no_key_value(client):
    lease = kb.acquire("groq-120b", (10, 10), max_wait_s=0.0)
    kb.release(lease, outcome="ok")
    response = client.get("/api/system/key-balancer-stats")
    assert SECRET not in response.text
    assert KEY_NAME in response.text            # the name may appear
