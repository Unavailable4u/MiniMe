"""
tests/unit/test_eo_panel_legacy_hints.py -- PV-09 of the provider consolidation.

Old key names live inside stored state: `key_overrides` in a resumed run, the
`exclude` set the executor builds from them for a "recheck" retry, an old Panel
plan. After the registry shrank to the catalog's pools, `GROQ_API_KEY_7` is no
longer an account. The Panel therefore passes every account name it is handed
through `resolve_legacy_key_env` before it uses it, and treats the answer as a
HINT (PD-11), never a requirement: an unusable name is never fatal here.

No test calls a provider; the role-prompt store (Redis) is stubbed out.
"""
import os
from unittest import mock

import pytest

from eo import model_catalog as mc
from eo import panel
from eo import registry


@pytest.fixture(autouse=True)
def clean_env():
    cleaned = {
        n: v for n, v in os.environ.items()
        if not n.startswith(("PROD_", "DEV_")) and n != "MINIME_USE_DEV_KEYS"
    }
    with mock.patch.dict(os.environ, cleaned, clear=True):
        registry.refresh_agent_capabilities()
        yield os.environ
    registry.refresh_agent_capabilities()


@pytest.fixture(autouse=True)
def fresh_warnings(monkeypatch):
    monkeypatch.setattr(mc, "_WARNED", set())


@pytest.fixture
def three_accounts(clean_env):
    """Three configured keys, as the guide's Panel hiring test asks for."""
    clean_env["PROD_GROQ_120B_KEY_1"] = "x"
    clean_env["PROD_GEMINI_KEY_1"] = "x"
    clean_env["PROD_ANTHROPIC_KEY_1"] = "x"
    registry.refresh_agent_capabilities()
    yield ["PROD_GROQ_120B_KEY_1", "PROD_GROQ_20B_KEY_1", "PROD_GEMINI_KEY_1", "PROD_ANTHROPIC_KEY_1"]


# ---------------------------------------------------------------------------
# resolve_key_overrides -- a stored plan's account names
# ---------------------------------------------------------------------------

def test_an_old_gemini_name_in_a_plan_resolves_to_the_gemini_pool_key():
    out = panel.resolve_key_overrides({"report_writer": "GEMINI_API_KEY_14"})
    assert out == {"report_writer": mc.primary_key("gemini")}
    assert out["report_writer"] == "PROD_GEMINI_KEY_1"


def test_every_old_provider_family_resolves_to_a_configured_pool(three_accounts):
    out = panel.resolve_key_overrides({
        "a": "GROQ_API_KEY_7", "b": "GEMINI_API_KEY", "c": "ANTHROPIC_API_KEY",
        "d": "OPENROUTER_API_KEY_3", "e": "CLOUDFLARE_API_KEY_5", "f": "MISTRAL_API_KEY_2",
        "g": "EO_INSPECTOR_GROQ_KEY_1", "h": "HUGGINGFACE_API_KEY_4",
    })
    for role, name in out.items():
        assert name in registry.AGENT_CAPABILITIES, (role, name)
        assert name.startswith("PROD_")


def test_a_list_of_names_and_a_nested_list_keep_their_shape():
    """eo/router.py records one name as a string and several as a list, and can
    even build [[a, b], c]; the shape must survive."""
    out = panel.resolve_key_overrides({
        "implementer": ["GROQ_API_KEY_9", "GEMINI_API_KEY_2"],
        "verifier": [["GROQ_API_KEY_9", "GROQ_API_KEY_10"], "GEMINI_API_KEY_2"],
    })
    assert out["implementer"] == ["PROD_GROQ_120B_KEY_1", "PROD_GEMINI_KEY_1"]
    assert out["verifier"] == [["PROD_GROQ_120B_KEY_1", "PROD_GROQ_120B_KEY_1"], "PROD_GEMINI_KEY_1"]


def test_new_names_come_back_unchanged(three_accounts):
    plan = {"x": "PROD_GEMINI_KEY_1", "y": ["PROD_ANTHROPIC_KEY_1", "PROD_GROQ_20B_KEY_1"]}
    assert panel.resolve_key_overrides(plan) == plan


def test_the_slot_of_the_role_picks_the_groq_pool():
    """Appendix B: an old Groq name goes to groq-20b for a `fast` role, otherwise groq-120b."""
    with mock.patch.dict(mc.ROLE_TO_SLOT, {"summariser": "fast", "coder": "code"}):
        out = panel.resolve_key_overrides({"summariser": "GROQ_API_KEY_7", "coder": "GROQ_API_KEY_7",
                                           "other": "GROQ_API_KEY_7"})
    assert out == {"summariser": "PROD_GROQ_20B_KEY_1", "coder": "PROD_GROQ_120B_KEY_1",
                   "other": "PROD_GROQ_120B_KEY_1"}


def test_an_unusable_name_is_left_alone_and_never_raises():
    """A typo is not a stored old name. The hint stays as it was, so whatever
    uses it later (PV-10's chain_step_for) reports it with its own KeyError."""
    out = panel.resolve_key_overrides({"x": "GROQ_APY_KEY", "y": 7, "z": None, "w": ["GROQ_APY_KEY", "GEMINI_API_KEY_1"]})
    assert out == {"x": "GROQ_APY_KEY", "y": 7, "z": None, "w": ["GROQ_APY_KEY", "PROD_GEMINI_KEY_1"]}


def test_the_input_is_not_modified_and_nothing_else_is_dropped():
    plan = {"a": "GEMINI_API_KEY_14", "b": ["GROQ_API_KEY_2"]}
    snapshot = {"a": "GEMINI_API_KEY_14", "b": ["GROQ_API_KEY_2"]}
    out = panel.resolve_key_overrides(plan)
    assert plan == snapshot
    assert set(out) == set(plan)
    assert out is not plan and out["b"] is not plan["b"]


def test_none_and_empty_plans_are_fine():
    assert panel.resolve_key_overrides(None) == {}
    assert panel.resolve_key_overrides({}) == {}


# ---------------------------------------------------------------------------
# _best_match(exclude=...) -- the executor's retry path
# ---------------------------------------------------------------------------

def test_an_excluded_old_name_excludes_the_account_it_now_means(three_accounts):
    """Before PV-09 an old name in `exclude` simply matched nothing and the
    retry could land on the same account again."""
    first = panel._best_match("implementer", {})
    assert first == "PROD_GROQ_120B_KEY_1"
    retry = panel._best_match("implementer", {}, exclude={"GROQ_API_KEY_7"})
    assert retry != first
    assert retry in registry.AGENT_CAPABILITIES


def test_a_new_name_in_exclude_still_works(three_accounts):
    assert panel._best_match("implementer", {}, exclude={"PROD_GROQ_120B_KEY_1"}) != "PROD_GROQ_120B_KEY_1"


def test_an_unknown_name_in_exclude_never_raises(three_accounts):
    assert panel._best_match("implementer", {}, exclude={"NOT_A_KEY", "GROQ_APY_KEY", 7}) in registry.AGENT_CAPABILITIES


def test_the_slot_of_the_role_is_used_for_an_old_groq_name(three_accounts):
    """With no slot an old Groq name means the 120b pool, so the retry moves to
    the next account (gpt-oss-20b's); on a `fast` role it means the 20b pool,
    so the retry lands on the 120b key instead."""
    assert panel._best_match("implementer", {}, exclude={"GROQ_API_KEY_7"}) == "PROD_GROQ_20B_KEY_1"
    with mock.patch.dict(mc.ROLE_TO_SLOT, {"implementer": "fast"}):
        assert panel._best_match("implementer", {}, exclude={"GROQ_API_KEY_7"}) == "PROD_GROQ_120B_KEY_1"


def test_excluding_everything_still_returns_an_account(three_accounts):
    """The old `exclude`/cooldown fallbacks are untouched: with every account
    excluded the function does not return None for a configured registry."""
    everything = set(registry.AGENT_CAPABILITIES) | {"GROQ_API_KEY_7", "GEMINI_API_KEY_1"}
    assert panel._best_match("implementer", {}, exclude=everything) in registry.AGENT_CAPABILITIES


def test_no_exclude_is_exactly_as_before(three_accounts):
    assert panel._best_match("implementer", {}) == panel._best_match("implementer", {}, exclude=None)
    assert panel._best_match("implementer", {}) == panel._best_match("implementer", {}, exclude=set())


# ---------------------------------------------------------------------------
# staff_task against the catalog view
# ---------------------------------------------------------------------------

@pytest.fixture
def no_store(monkeypatch):
    monkeypatch.setattr(panel, "_get_or_write_role_prompt", lambda role, *a, **k: f"brief for {role}")
    monkeypatch.setattr(panel, "record_role_hires", lambda names: None)


def test_hiring_works_against_three_accounts(three_accounts, no_store):
    hires = panel.staff_task({"suggested_agents": ["implementer", "verifier", "researcher", "writer"]},
                             quota_status={})
    assert [h["role"] for h in hires] == ["implementer", "verifier", "researcher", "writer"]
    for hire in hires:
        assert hire["agent_key"] in registry.AGENT_CAPABILITIES
        assert hire["brief"] == f"brief for {hire['role']}"


def test_every_role_tag_the_old_table_had_can_be_hired(no_store):
    import json
    import pathlib
    before = json.loads((pathlib.Path(__file__).resolve().parents[1] / "fixtures" / "registry_before.json")
                        .read_text(encoding="utf-8"))
    tags = sorted({t for entry in before.values() for t in entry["natural_roles"]})
    hires = panel.staff_task({"suggested_agents": tags}, quota_status={})
    assert [h["role"] for h in hires] == tags
    assert all(h["agent_key"] in registry.AGENT_CAPABILITIES for h in hires)


def test_a_hired_key_is_a_hint_not_a_pin_so_it_is_always_a_catalog_name(three_accounts, no_store):
    hires = panel.staff_task({"suggested_agents": ["implementer"]}, quota_status={})
    assert hires[0]["agent_key"].startswith("PROD_")


def test_the_panel_prompt_text_says_a_choice_is_a_preference():
    """PV-09 step 4: nothing in the Panel's own prompts lists accounts, so there
    is no list to reword; the module docstring of the hiring function says the
    returned account is a preference."""
    doc = panel.staff_task.__doc__
    assert "hint" in doc.lower() or "preference" in doc.lower()
