"""
tests/unit/test_eo_worker_pool.py — Patch 7e-S2, rewritten in PV-09.

eo/worker_pool.py is the shared selection logic behind any parallel fan-out pool
(agents/code_writers.py today, agents/content_adapter_pool.py per the module
docstring): which accounts are ELIGIBLE for a given role_tag (_eligible_pool),
and which `worker_count` of them get used (_select_workers) -- either a
Panel-driven key_override taken verbatim, or, since PV-09, the configured keys
CYCLED to exactly `worker_count` entries, the keys of the role's preferred pool
first. The old quota-ranked fairness rotation (least-used accounts first, at most
one worker per account) is gone: with a handful of accounts it silently cut the
parallel workers of Expert and Beast modes. The returned keys are HINTS (PD-11),
so a repeated key is fine; the balancer decides at call time.

Style/isolation notes:
  - eo/registry.py's AGENT_CAPABILITIES is real production config. Most tests
    patch a small fixed fake dict into eo.worker_pool.AGENT_CAPABILITIES (a
    bound name, per conftest.py's documented gotcha, so it is patched there and
    not on eo.registry). The real-registry tests at the end use the real one.
  - relay.emitter.emit_event is bound the same top-level way, so it's patched
    as eo.worker_pool.emit_event.
  - The environment is cleaned of key variables, so the result does not depend
    on the developer's own .env.
"""
import os
from unittest import mock
from unittest.mock import MagicMock

import pytest

from eo import model_catalog as mc
from eo import registry
from eo import worker_pool
from eo.worker_pool import _eligible_pool, _select_workers

FAKE_CAPABILITIES = {
    "KEY_A": {"natural_roles": ["implementer"]},
    "KEY_B": {"natural_roles": ["implementer", "content_writer"]},
    "KEY_C": {"natural_roles": ["content_writer"]},
    "KEY_D": {"natural_roles": ["implementer"]},
    "KEY_E": {"natural_roles": []},
}


@pytest.fixture(autouse=True)
def patch_registry(monkeypatch):
    monkeypatch.setattr(worker_pool, "AGENT_CAPABILITIES", FAKE_CAPABILITIES)


@pytest.fixture(autouse=True)
def clean_env():
    cleaned = {
        n: v for n, v in os.environ.items()
        if not n.startswith(("PROD_", "DEV_")) and n != "MINIME_USE_DEV_KEYS"
    }
    with mock.patch.dict(os.environ, cleaned, clear=True):
        yield os.environ
    # the environment is back to the real one; rebuild the live registry from it
    registry.refresh_agent_capabilities()


@pytest.fixture
def mock_emit(monkeypatch):
    mock_ = MagicMock()
    monkeypatch.setattr(worker_pool, "emit_event", mock_)
    return mock_


# ---------------------------------------------------------------------------
# _eligible_pool
# ---------------------------------------------------------------------------

def test_eligible_pool_filters_by_role_tag():
    assert sorted(_eligible_pool("implementer")) == ["KEY_A", "KEY_B", "KEY_D"]


def test_eligible_pool_a_role_tag_can_span_multiple_accounts():
    assert sorted(_eligible_pool("content_writer")) == ["KEY_B", "KEY_C"]


def test_eligible_pool_unknown_role_tag_returns_empty():
    assert _eligible_pool("nonexistent_tag") == []


def test_eligible_pool_account_with_no_natural_roles_never_matches():
    assert "KEY_E" not in _eligible_pool("implementer")
    assert "KEY_E" not in _eligible_pool("content_writer")


def test_eligible_pool_missing_natural_roles_key_treated_as_empty(monkeypatch):
    """info.get("natural_roles", []) -- an account dict missing the key
    entirely must not raise, just never match anything."""
    monkeypatch.setattr(worker_pool, "AGENT_CAPABILITIES", {"KEY_X": {}})
    assert _eligible_pool("implementer") == []


# ---------------------------------------------------------------------------
# _select_workers -- key_override path (unchanged by PV-09)
# ---------------------------------------------------------------------------

def test_select_workers_key_override_string_wrapped_in_list():
    result = _select_workers("implementer", worker_count=2, key_override="KEY_Z")
    assert result == ["KEY_Z"]


def test_select_workers_key_override_list_passed_through():
    result = _select_workers("implementer", worker_count=2, key_override=["KEY_Z", "KEY_Y"])
    assert result == ["KEY_Z", "KEY_Y"]


def test_select_workers_key_override_does_not_emit_event(mock_emit):
    """Documented deliberately: key_override is the Panel's own explicit
    choice, not a rotation decision -- no worker_pool_selection event."""
    _select_workers("implementer", worker_count=1, key_override="KEY_Z")
    mock_emit.assert_not_called()


def test_select_workers_key_override_ignores_eligible_pool():
    """A key_override wins outright even if it names an account that
    isn't tagged for this role_tag at all -- the Panel already made an
    informed choice, this function doesn't second-guess it."""
    result = _select_workers("implementer", worker_count=1, key_override="KEY_C")
    assert result == ["KEY_C"]


def test_select_workers_key_override_wins_even_when_the_pool_is_empty():
    assert _select_workers("nonexistent_tag", worker_count=3, key_override="KEY_Z") == ["KEY_Z"]


# ---------------------------------------------------------------------------
# _select_workers -- exactly worker_count entries, cycling the configured keys
# ---------------------------------------------------------------------------

def test_select_workers_returns_exactly_worker_count_entries():
    for count in (1, 2, 3, 4, 5, 8, 20):
        assert len(_select_workers("implementer", worker_count=count)) == count


def test_select_workers_more_workers_than_accounts_cycles_the_keys():
    """The point of PV-09 step 3: three eligible accounts, five workers. The old
    code returned three, so an Expert or Beast run lost two parallel workers."""
    result = _select_workers("implementer", worker_count=5)
    assert result == ["KEY_A", "KEY_B", "KEY_D", "KEY_A", "KEY_B"]


def test_select_workers_fewer_workers_than_accounts_takes_the_first_ones():
    assert _select_workers("implementer", worker_count=1) == ["KEY_A"]
    assert _select_workers("implementer", worker_count=2) == ["KEY_A", "KEY_B"]


def test_select_workers_zero_or_negative_count_returns_nothing():
    assert _select_workers("implementer", worker_count=0) == []
    assert _select_workers("implementer", worker_count=-3) == []


def test_select_workers_every_returned_key_is_an_eligible_account():
    eligible = set(_eligible_pool("implementer"))
    assert set(_select_workers("implementer", worker_count=11)) <= eligible


def test_select_workers_returns_a_fresh_list_each_call():
    first = _select_workers("implementer", worker_count=2)
    first.append("junk")
    assert _select_workers("implementer", worker_count=2) == ["KEY_A", "KEY_B"]


def test_select_workers_empty_pool_raises():
    with pytest.raises(RuntimeError, match="nonexistent_tag"):
        _select_workers("nonexistent_tag", worker_count=2)


def test_select_workers_empty_pool_raises_even_for_zero_workers():
    with pytest.raises(RuntimeError, match="nonexistent_tag"):
        _select_workers("nonexistent_tag", worker_count=0)


def test_select_workers_ignores_quota_data_entirely():
    """The ranking by today's usage is gone: the module does not even import
    the quota snapshot any more."""
    assert not hasattr(worker_pool, "get_quota_snapshot")


def test_select_workers_role_tag_can_overlap_accounts():
    """KEY_B carries both tags; selecting for one tag is not affected by the other."""
    assert _select_workers("content_writer", worker_count=3) == ["KEY_B", "KEY_C", "KEY_B"]


def test_select_workers_emits_selection_event(mock_emit):
    _select_workers("implementer", worker_count=2, session_id="sess-1", agent_name="code_writers")
    mock_emit.assert_called_once_with(
        "worker_pool_selection", session_id="sess-1", agent="code_writers",
        payload={"role_tag": "implementer", "worker_count": 2, "pool_size": 3,
                 "selected": ["KEY_A", "KEY_B"]},
    )


def test_select_workers_event_reports_the_full_cycled_list(mock_emit):
    _select_workers("implementer", worker_count=4, session_id="s", agent_name="x")
    payload = mock_emit.call_args.kwargs["payload"]
    assert payload["selected"] == ["KEY_A", "KEY_B", "KEY_D", "KEY_A"]
    assert payload["pool_size"] == 3 and payload["worker_count"] == 4


# ---------------------------------------------------------------------------
# _select_workers -- the role's preferred pool first
# ---------------------------------------------------------------------------

def _four_pool_capabilities(extra=()):
    names = ["PROD_ANTHROPIC_KEY_1", "PROD_GEMINI_KEY_1", "PROD_GROQ_20B_KEY_1", "PROD_GROQ_120B_KEY_1", *extra]
    return {name: {"natural_roles": ["implementer"]} for name in names}


def test_the_preferred_pool_of_the_role_comes_first(monkeypatch):
    """`implementer` is on the `code` slot: Haiku's pool first, then gpt-oss-120b's,
    then Gemini's (the slot's order), then the rest (gpt-oss-20b)."""
    monkeypatch.setattr(worker_pool, "AGENT_CAPABILITIES", _four_pool_capabilities())
    monkeypatch.setitem(mc.ROLE_TO_SLOT, "implementer", "code")
    assert _select_workers("implementer", worker_count=4) == [
        "PROD_ANTHROPIC_KEY_1", "PROD_GROQ_120B_KEY_1", "PROD_GEMINI_KEY_1", "PROD_GROQ_20B_KEY_1",
    ]


def test_a_role_with_no_slot_prefers_the_work_slot_without_a_warning(monkeypatch, caplog):
    monkeypatch.setattr(worker_pool, "AGENT_CAPABILITIES", _four_pool_capabilities())
    monkeypatch.setattr(mc, "_WARNED", set())
    monkeypatch.delitem(mc.ROLE_TO_SLOT, "implementer")  # PV-11c mapped it to `code`
    with caplog.at_level("WARNING"):
        result = _select_workers("implementer", worker_count=4)
    assert result[0] == "PROD_GROQ_120B_KEY_1"
    assert result == ["PROD_GROQ_120B_KEY_1", "PROD_ANTHROPIC_KEY_1", "PROD_GEMINI_KEY_1", "PROD_GROQ_20B_KEY_1"]
    assert caplog.records == []  # a role tag is not an unknown ROLE; no catalog warning


def test_the_fast_slot_prefers_the_small_groq_pool(monkeypatch):
    monkeypatch.setattr(worker_pool, "AGENT_CAPABILITIES", _four_pool_capabilities())
    monkeypatch.setitem(mc.ROLE_TO_SLOT, "implementer", "fast")
    assert _select_workers("implementer", worker_count=1) == ["PROD_GROQ_20B_KEY_1"]


def test_all_keys_of_the_preferred_pool_come_before_the_next_pool(monkeypatch, clean_env):
    monkeypatch.delitem(mc.ROLE_TO_SLOT, "implementer")  # the work slot's order (PV-11c mapped it to `code`)
    clean_env["PROD_GROQ_120B_KEY_1"] = "x"
    clean_env["PROD_GROQ_120B_KEY_2"] = "x"
    caps = _four_pool_capabilities(extra=["PROD_GROQ_120B_KEY_2"])
    monkeypatch.setattr(worker_pool, "AGENT_CAPABILITIES", caps)
    result = _select_workers("implementer", worker_count=6)
    assert result[:2] == ["PROD_GROQ_120B_KEY_1", "PROD_GROQ_120B_KEY_2"]
    assert result[2:5] == ["PROD_ANTHROPIC_KEY_1", "PROD_GEMINI_KEY_1", "PROD_GROQ_20B_KEY_1"]
    assert result[5] == "PROD_GROQ_120B_KEY_1"  # then it cycles


def test_accounts_in_no_known_pool_come_last_in_registry_order(monkeypatch):
    caps = {"KEY_A": {"natural_roles": ["implementer"]},
            "PROD_GEMINI_KEY_1": {"natural_roles": ["implementer"]},
            "KEY_B": {"natural_roles": ["implementer"]}}
    monkeypatch.setattr(worker_pool, "AGENT_CAPABILITIES", caps)
    assert _select_workers("implementer", worker_count=3) == ["PROD_GEMINI_KEY_1", "KEY_A", "KEY_B"]


def test_a_key_that_is_not_the_role_tags_is_never_added(monkeypatch):
    caps = _four_pool_capabilities()
    caps["PROD_GEMINI_KEY_1"] = {"natural_roles": ["somebody_else"]}
    monkeypatch.setattr(worker_pool, "AGENT_CAPABILITIES", caps)
    assert "PROD_GEMINI_KEY_1" not in _select_workers("implementer", worker_count=9)


# ---------------------------------------------------------------------------
# _select_workers -- against the real registry (the guide's PV-09 test)
# ---------------------------------------------------------------------------

@pytest.fixture
def real_registry(monkeypatch, clean_env):
    """Use eo.registry's live table (the module reads it lazily when its own
    name is None). `clean_env` rebuilds that table from the real environment
    when the test ends."""
    monkeypatch.setattr(worker_pool, "AGENT_CAPABILITIES", None)
    registry.refresh_agent_capabilities()
    return clean_env


def test_four_keys_configured_five_workers_returns_five(real_registry):
    for name in ("PROD_GROQ_120B_KEY_1", "PROD_GROQ_20B_KEY_1", "PROD_GEMINI_KEY_1", "PROD_ANTHROPIC_KEY_1"):
        real_registry[name] = "x"
    registry.refresh_agent_capabilities()
    assert len(registry.AGENT_CAPABILITIES) == 4
    result = _select_workers("implementer", 5)
    assert len(result) == 5
    assert set(result) <= set(registry.AGENT_CAPABILITIES)
    assert len(_select_workers("implementer", 1)) == 1


def test_a_fresh_checkout_with_no_keys_still_gets_every_worker(real_registry):
    assert len(_select_workers("implementer", 8)) == 8


def test_every_role_tag_the_old_registry_had_can_still_be_selected(real_registry):
    import json
    import pathlib
    before = json.loads((pathlib.Path(__file__).resolve().parents[1] / "fixtures" / "registry_before.json")
                        .read_text(encoding="utf-8"))
    tags = {t for entry in before.values() for t in entry["natural_roles"]}
    for tag in sorted(tags):
        assert len(_select_workers(tag, 3)) == 3, tag


def test_adding_a_key_changes_who_gets_selected_with_no_code_change(real_registry, monkeypatch):
    monkeypatch.delitem(mc.ROLE_TO_SLOT, "implementer")  # the work slot's order (PV-11c mapped it to `code`)
    real_registry["PROD_GROQ_120B_KEY_1"] = "x"
    real_registry["PROD_GROQ_120B_KEY_2"] = "x"
    registry.refresh_agent_capabilities()
    result = _select_workers("implementer", 3)
    assert result[:2] == ["PROD_GROQ_120B_KEY_1", "PROD_GROQ_120B_KEY_2"]
