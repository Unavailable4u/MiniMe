"""
tests/unit/test_eo_quota_sentinel.py: Patch 7d, reworked in PV-15 (13b).

eo/quota_sentinel.py was slimmed in PV-15: it keeps get_usage_history,
get_usage_history_scoped and get_ledger_event_counts as they were, and
get_quota_snapshot keeps its NAME and SHAPE but is computed without the rate
ledger or QUOTA_CONFIG. check_and_alert, get_rate_window_snapshot, the Tavily
monthly special case, the Cloudflare neuron code and _model_for are deleted,
and so are their tests (listed in PATCHES.md).

Style/isolation notes:
  - eo/registry.py's AGENT_CAPABILITIES is replaced by a small fixed set of
    fake accounts (the functions import it inside their bodies, so the
    attribute is read at call time).
  - memory.bus needs no mocking: tests/conftest.py swaps in an in-memory fake
    Redis before every test, so seeding usage via memory.bus.write() with the
    exact key shape log_usage() writes reaches quota_sentinel's own reads.
  - The key balancer is reset per test (a fresh KeyBalancer), so
    `cooling_down` reflects only what the test marks unhealthy.
  - No date-freezing library is available: tests use the same date.today() the
    code under test uses.
"""
from datetime import date, timedelta

import pytest

import eo.quota_sentinel as qs
from memory.bus import write as bus_write

FAKE_CAPS = {
    "PROD_GROQ_120B_KEY_1": {"provider": "groq"},
    "PROD_GROQ_120B_KEY_2": {"provider": "groq"},
    "PROD_GEMINI_KEY_1": {"provider": "gemini"},
    "PROD_ANTHROPIC_KEY_1": {"provider": "anthropic"},
    "WITH_EXPLICIT_ID": {"provider": "groq", "key_id": "EXPLICIT_KEY_ID"},
}

# Every field the snapshot returned before PV-15; the shape consumers read.
SNAPSHOT_FIELDS = {"used", "quota", "pct", "unit", "unit_mismatch", "unmetered",
                   "cooldown_until", "cooling_down"}


@pytest.fixture(autouse=True)
def _fake_registry_and_balancer(monkeypatch):
    import eo.registry as registry_module
    from utils import key_balancer

    monkeypatch.setattr(registry_module, "AGENT_CAPABILITIES", dict(FAKE_CAPS))
    key_balancer.reset_balancer()
    yield
    key_balancer.reset_balancer()


def _seed_usage(provider, key_id, day, requests=0, tokens=0, model=None):
    record = {"requests": requests, "tokens": tokens}
    if model is not None:
        record["model"] = model
    bus_write(f"usage:{provider}:{key_id}:{day}", record)


# ---------------------------------------------------------------------
# _key_id_for
# ---------------------------------------------------------------------

def test_key_id_for_uses_explicit_key_id_field():
    assert qs._key_id_for("WITH_EXPLICIT_ID", "groq") == "EXPLICIT_KEY_ID"


def test_key_id_for_falls_back_to_agent_key_when_field_absent():
    assert qs._key_id_for("PROD_GROQ_120B_KEY_1", "groq") == "PROD_GROQ_120B_KEY_1"


def test_key_id_for_falls_back_when_agent_key_not_registered_at_all():
    assert qs._key_id_for("NOT_REGISTERED", "groq") == "NOT_REGISTERED"


# ---------------------------------------------------------------------
# get_quota_snapshot (PV-15: same names and shape, no quota figures)
# ---------------------------------------------------------------------

def test_snapshot_has_one_entry_per_configured_key_plus_perplexity():
    snap = qs.get_quota_snapshot()
    assert set(snap) == set(FAKE_CAPS) | {"PERPLEXITY_API_KEY"}


def test_every_entry_has_exactly_the_fields_consumers_read():
    for key, entry in qs.get_quota_snapshot().items():
        assert set(entry) == SNAPSHOT_FIELDS, key


def test_entries_carry_no_quota_and_are_unmetered_requests():
    for key, entry in qs.get_quota_snapshot().items():
        assert entry["quota"] is None and entry["pct"] is None, key
        assert entry["unit"] == "requests", key
        assert entry["unmetered"] is True and entry["unit_mismatch"] is False, key
        assert entry["cooldown_until"] is None, key


def test_used_is_todays_request_count_from_the_per_day_counter():
    today = date.today().isoformat()
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    _seed_usage("groq", "PROD_GROQ_120B_KEY_1", today, requests=12, tokens=900)
    _seed_usage("groq", "PROD_GROQ_120B_KEY_1", yesterday, requests=99)
    snap = qs.get_quota_snapshot()
    assert snap["PROD_GROQ_120B_KEY_1"]["used"] == 12
    assert snap["PROD_GROQ_120B_KEY_2"]["used"] == 0


def test_used_for_an_entry_with_an_explicit_key_id_reads_that_key_id():
    today = date.today().isoformat()
    _seed_usage("groq", "EXPLICIT_KEY_ID", today, requests=4)
    assert qs.get_quota_snapshot()["WITH_EXPLICIT_ID"]["used"] == 4


def test_the_perplexity_entry_reads_the_search_usage_counter():
    today = date.today().isoformat()
    _seed_usage("perplexity", "PERPLEXITY_API_KEY", today, requests=7)
    entry = qs.get_quota_snapshot()["PERPLEXITY_API_KEY"]
    assert entry["used"] == 7 and entry["unit"] == "requests"


def test_cooling_down_follows_the_key_balancer(monkeypatch):
    from utils import key_balancer

    monkeypatch.setattr(key_balancer, "is_blocked", lambda key_env: key_env == "PROD_GROQ_120B_KEY_1")
    snap = qs.get_quota_snapshot()
    assert snap["PROD_GROQ_120B_KEY_1"]["cooling_down"] is True
    assert snap["PROD_GROQ_120B_KEY_2"]["cooling_down"] is False


def test_a_balancer_error_reads_as_available(monkeypatch):
    from utils import key_balancer

    def _boom(key_env):
        raise RuntimeError("balancer down")

    monkeypatch.setattr(key_balancer, "is_blocked", _boom)
    assert qs.get_quota_snapshot()["PROD_GROQ_120B_KEY_1"]["cooling_down"] is False


def test_the_module_no_longer_imports_the_retired_machinery():
    import ast
    import inspect

    imported = set()
    for node in ast.walk(ast.parse(inspect.getsource(qs))):
        if isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
            imported.update(a.name for a in node.names)
        elif isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
    assert not any("rate_ledger" in name for name in imported)
    assert "QUOTA_CONFIG" not in imported
    for name in ("check_and_alert", "get_rate_window_snapshot", "_tavily_usage_this_month",
                 "_model_for", "TAVILY_MONTHLY_QUOTA"):
        assert not hasattr(qs, name), name


# ---------------------------------------------------------------------
# get_usage_history: the Perplexity key is walked too
# ---------------------------------------------------------------------

def test_usage_history_includes_a_perplexity_row():
    today = date.today().isoformat()
    _seed_usage("perplexity", "PERPLEXITY_API_KEY", today, requests=3, tokens=0)
    result = qs.get_usage_history(days=1)
    assert result["accounts"]["PERPLEXITY_API_KEY"]["provider"] == "perplexity"
    assert result["accounts"]["PERPLEXITY_API_KEY"]["requests"] == [3]
    assert result["providers"]["perplexity"]["requests"] == [3]


def test_usage_history_has_one_account_row_per_configured_key_plus_perplexity():
    result = qs.get_usage_history(days=2)
    assert set(result["accounts"]) == set(FAKE_CAPS) | {"PERPLEXITY_API_KEY"}
    assert set(result) == {"dates", "providers", "accounts"}


# ---------------------------------------------------------------------
# get_usage_history
# ---------------------------------------------------------------------

def test_get_usage_history_dates_are_oldest_to_newest_ending_today():
    result = qs.get_usage_history(days=3)
    today = date.today()
    expected = [(today - timedelta(days=i)).isoformat() for i in (2, 1, 0)]
    assert result["dates"] == expected


def test_get_usage_history_sums_per_provider_across_multiple_accounts():
    today = date.today().isoformat()
    _seed_usage("groq", "PROD_GROQ_120B_KEY_1", today, requests=5, tokens=100)
    _seed_usage("groq", "PROD_GROQ_120B_KEY_2", today, requests=7, tokens=200)

    result = qs.get_usage_history(days=1)

    assert result["providers"]["groq"]["tokens"] == [300]
    assert result["providers"]["groq"]["requests"] == [12]
    assert result["providers"]["groq"]["total_tokens"] == 300
    assert result["providers"]["groq"]["avg_tokens_per_day"] == pytest.approx(300.0)


def test_get_usage_history_per_account_breakdown_matches_provider_sum():
    today = date.today().isoformat()
    _seed_usage("gemini", "PROD_GEMINI_KEY_1", today, requests=2, tokens=40)

    result = qs.get_usage_history(days=1)

    assert result["accounts"]["PROD_GEMINI_KEY_1"]["provider"] == "gemini"
    assert result["accounts"]["PROD_GEMINI_KEY_1"]["tokens"] == [40]
    assert result["accounts"]["PROD_GEMINI_KEY_1"]["requests"] == [2]
    assert result["providers"]["gemini"]["tokens"] == [40]


def test_get_usage_history_zero_days_does_not_raise():
    """days=0 must not divide by zero computing avg_tokens_per_day."""
    result = qs.get_usage_history(days=0)
    assert result["dates"] == []
    for series in result["providers"].values():
        assert series["avg_tokens_per_day"] == 0.0


# ---------------------------------------------------------------------
# get_usage_history_scoped
# ---------------------------------------------------------------------

def test_get_usage_history_scoped_domain_only():
    today = date.today().isoformat()
    bus_write(f"usage_by_domain:coding:{today}", {"requests": 3, "tokens": 60})

    result = qs.get_usage_history_scoped(days=1, domain="coding")

    assert result["domain"]["tokens"] == [60]
    assert result["domain"]["requests"] == [3]
    assert result["domain"]["total_tokens"] == 60
    assert result["workspace"] is None


def test_get_usage_history_scoped_workspace_only():
    today = date.today().isoformat()
    bus_write(f"usage_by_workspace:ws-1:{today}", {"requests": 1, "tokens": 10})

    result = qs.get_usage_history_scoped(days=1, workspace_id="ws-1")

    assert result["workspace"]["tokens"] == [10]
    assert result["domain"] is None


def test_get_usage_history_scoped_domain_and_workspace_are_independent():
    """Both given -- must be two SEPARATE series read from their own
    keys, not intersected/combined into one number."""
    today = date.today().isoformat()
    bus_write(f"usage_by_domain:coding:{today}", {"requests": 3, "tokens": 60})
    bus_write(f"usage_by_workspace:ws-1:{today}", {"requests": 1, "tokens": 10})

    result = qs.get_usage_history_scoped(days=1, domain="coding", workspace_id="ws-1")

    assert result["domain"]["tokens"] == [60]
    assert result["workspace"]["tokens"] == [10]


def test_get_usage_history_scoped_neither_argument_returns_none_for_both():
    result = qs.get_usage_history_scoped(days=2)
    assert result["domain"] is None
    assert result["workspace"] is None
    assert len(result["dates"]) == 2


# ---------------------------------------------------------------------
# get_ledger_event_counts
# ---------------------------------------------------------------------

def test_get_ledger_event_counts_reads_seeded_counter():
    bus_write("ledger_events:sess-42", {"wait": 2, "reroute": 1, "provider_failure": 0})
    assert qs.get_ledger_event_counts("sess-42") == {
        "wait": 2, "reroute": 1, "provider_failure": 0,
    }


def test_get_ledger_event_counts_defaults_when_nothing_recorded():
    assert qs.get_ledger_event_counts("sess-never-ran") == {
        "wait": 0, "reroute": 0, "provider_failure": 0,
    }


@pytest.mark.parametrize("falsy_session_id", [None, ""])
def test_get_ledger_event_counts_falsy_session_id_short_circuits(falsy_session_id):
    """A falsy session_id must return the zero dict directly, without
    even attempting a bus read keyed on an empty/None session id."""
    assert qs.get_ledger_event_counts(falsy_session_id) == {
        "wait": 0, "reroute": 0, "provider_failure": 0,
    }
