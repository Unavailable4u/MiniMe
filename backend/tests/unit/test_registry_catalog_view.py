"""
tests/unit/test_registry_catalog_view.py -- PV-09 of the provider consolidation.

eo/registry.py's AGENT_CAPABILITIES used to be a hand-written table of 53
accounts keyed by retired key names. It is now a VIEW of the model catalog: one
entry per configured production key (every name `pool_keys(pool)` returns for
the four pools), each carrying the same three fields as before (`provider`,
`strengths`, `natural_roles`), and `natural_roles` is the FULL union of the role
tags the old table held (every model can serve every role; the preference lives
in the slot chains, PV-10).

`tests/fixtures/registry_before.json` is the snapshot of the old table taken at
the start of PV-09 (account name -> provider and sorted role tags). It is the
reference these tests check "no role tag lost" against.

No test calls a provider. The environment is cleaned by a fixture, and the
real registry is rebuilt from the real environment when each test ends.
"""
import json
import os
import pathlib
from unittest import mock

import pytest

from eo import model_catalog as mc
from eo import registry

BACKEND = pathlib.Path(__file__).resolve().parents[2]
BEFORE = json.loads((BACKEND / "tests" / "fixtures" / "registry_before.json").read_text(encoding="utf-8"))
OLD_TAGS = {tag for entry in BEFORE.values() for tag in entry["natural_roles"]}
FIELDS = {"provider", "strengths", "natural_roles"}


def _clean_env():
    return {
        name: value for name, value in os.environ.items()
        if not name.startswith(("PROD_", "DEV_")) and name not in {"MINIME_USE_DEV_KEYS", "PERPLEXITY_API_KEY"}
    }


@pytest.fixture(autouse=True)
def env():
    """No key variable from the developer's shell; the registry is rebuilt from
    the clean environment for the test and from the real one afterwards."""
    with mock.patch.dict(os.environ, _clean_env(), clear=True):
        registry.refresh_agent_capabilities()
        yield os.environ
    registry.refresh_agent_capabilities()


# ---------------------------------------------------------------------------
# The snapshot itself
# ---------------------------------------------------------------------------

def test_the_snapshot_is_the_old_table():
    assert len(BEFORE) == 53
    assert len(OLD_TAGS) == 40
    assert all(set(entry) == {"provider", "natural_roles"} for entry in BEFORE.values())


# ---------------------------------------------------------------------------
# One entry per configured key, nothing lost
# ---------------------------------------------------------------------------

def test_no_key_set_gives_one_placeholder_entry_per_pool():
    """The registry is never empty (tests, a fresh checkout): each pool holds
    its primary_key name as a placeholder."""
    assert set(registry.AGENT_CAPABILITIES) == {mc.primary_key(pool) for pool in mc.POOLS}
    assert set(registry.AGENT_CAPABILITIES) == {
        "PROD_GROQ_120B_KEY_1", "PROD_GROQ_20B_KEY_1", "PROD_GEMINI_KEY_1", "PROD_ANTHROPIC_KEY_1",
    }


def test_every_entry_has_exactly_the_three_old_fields():
    for name, entry in registry.AGENT_CAPABILITIES.items():
        assert set(entry) == FIELDS, name
        assert entry["provider"] in mc.PROVIDERS, name
        assert isinstance(entry["strengths"], list) and entry["strengths"], name
        assert all(isinstance(s, str) and s for s in entry["strengths"]), name


def test_the_union_of_role_tags_equals_the_union_before():
    union = {tag for entry in registry.AGENT_CAPABILITIES.values() for tag in entry["natural_roles"]}
    assert union == OLD_TAGS


def test_every_old_tag_still_has_at_least_one_candidate():
    for tag in sorted(OLD_TAGS):
        candidates = [k for k, e in registry.AGENT_CAPABILITIES.items() if tag in e["natural_roles"]]
        assert candidates, f"role tag {tag!r} has no account"


def test_every_entry_carries_every_tag_and_no_two_entries_share_a_list():
    """Every model can serve every role. The lists are independent copies, so
    one caller editing an entry cannot change another."""
    entries = list(registry.AGENT_CAPABILITIES.values())
    for entry in entries:
        assert set(entry["natural_roles"]) == OLD_TAGS
        assert len(entry["natural_roles"]) == len(OLD_TAGS)
    assert len({id(e["natural_roles"]) for e in entries}) == len(entries)
    assert len({id(e["strengths"]) for e in entries}) == len(entries)


def test_each_entry_takes_its_provider_and_strengths_from_its_pool(env):
    env["PROD_GROQ_120B_KEY_1"] = "x"
    env["PROD_GROQ_20B_KEY_1"] = "x"
    env["PROD_GEMINI_KEY_1"] = "x"
    env["PROD_ANTHROPIC_KEY_1"] = "x"
    registry.refresh_agent_capabilities()
    for pool, spec in mc.POOLS.items():
        entry = registry.AGENT_CAPABILITIES[mc.primary_key(pool)]
        assert entry["provider"] == spec["provider"]
        assert entry["strengths"] == spec["strengths"]


def test_configured_keys_replace_the_placeholders(env):
    env["PROD_GROQ_120B_KEY_1"] = "x"
    env["PROD_GEMINI_KEY_1"] = "x"
    registry.refresh_agent_capabilities()
    names = set(registry.AGENT_CAPABILITIES)
    # a configured pool lists its keys; a pool with none keeps its placeholder
    assert names == {"PROD_GROQ_120B_KEY_1", "PROD_GROQ_20B_KEY_1", "PROD_GEMINI_KEY_1", "PROD_ANTHROPIC_KEY_1"}


def test_adding_a_key_adds_one_account_with_no_code_change(env):
    before = set(registry.AGENT_CAPABILITIES)
    env["PROD_GROQ_120B_KEY_2"] = "x"
    registry.refresh_agent_capabilities()
    after = set(registry.AGENT_CAPABILITIES)
    assert after - before == {"PROD_GROQ_120B_KEY_2"}
    # the first key of that pool was a placeholder; with key_2 set and key_1
    # not, the pool lists key_2 only, so the count is unchanged.
    env["PROD_GROQ_120B_KEY_1"] = "x"
    registry.refresh_agent_capabilities()
    assert set(registry.AGENT_CAPABILITIES) == after | {"PROD_GROQ_120B_KEY_1"}
    assert len(registry.AGENT_CAPABILITIES) == 5


def test_a_key_in_the_environment_is_listed_by_name_never_by_value(env):
    env["PROD_ANTHROPIC_KEY_1"] = "sk-ant-not-a-real-key-0000000000"
    registry.refresh_agent_capabilities()
    assert "sk-ant" not in json.dumps(registry.AGENT_CAPABILITIES)


def test_dev_keys_switch_every_pool_to_its_dev_key(env):
    env["MINIME_USE_DEV_KEYS"] = "1"
    env["DEV_GROQ_API_KEY"] = "x"
    env["DEV_GEMINI_API_KEY"] = "x"
    env["PROD_GROQ_120B_KEY_1"] = "x"  # ignored in dev mode
    registry.refresh_agent_capabilities()
    names = set(registry.AGENT_CAPABILITIES)
    assert "DEV_GROQ_API_KEY" in names and "DEV_GEMINI_API_KEY" in names
    assert "PROD_GROQ_120B_KEY_1" not in names
    # groq-120b and groq-20b share one dev key: one entry, not two
    assert sorted(names).count("DEV_GROQ_API_KEY") == 1
    # a dev pool with no key set still has its placeholder, so the table is never empty
    assert "PROD_ANTHROPIC_KEY_1" in names


def test_no_retired_key_name_is_an_account_any_more(env):
    env["GROQ_API_KEY"] = "x"
    env["GEMINI_API_KEY_1"] = "x"
    registry.refresh_agent_capabilities()
    for name in registry.AGENT_CAPABILITIES:
        assert name.startswith(("PROD_", "DEV_")), name


# ---------------------------------------------------------------------------
# refresh_agent_capabilities
# ---------------------------------------------------------------------------

def test_refresh_updates_the_same_dict_in_place(env):
    """eo.panel, eo.dynamic_chain and others bind `AGENT_CAPABILITIES` at import
    time, so a refresh must change the object they hold, not replace it."""
    import eo.panel
    import eo.dynamic_chain
    held = registry.AGENT_CAPABILITIES
    env["PROD_GEMINI_KEY_2"] = "x"
    returned = registry.refresh_agent_capabilities()
    assert registry.AGENT_CAPABILITIES is held
    assert returned is held
    assert eo.panel.AGENT_CAPABILITIES is held
    assert eo.dynamic_chain.AGENT_CAPABILITIES is held
    assert "PROD_GEMINI_KEY_2" in eo.panel.AGENT_CAPABILITIES


def test_refresh_drops_a_key_that_was_removed(env):
    env["PROD_GEMINI_KEY_2"] = "x"
    registry.refresh_agent_capabilities()
    assert "PROD_GEMINI_KEY_2" in registry.AGENT_CAPABILITIES
    del env["PROD_GEMINI_KEY_2"]
    registry.refresh_agent_capabilities()
    assert "PROD_GEMINI_KEY_2" not in registry.AGENT_CAPABILITIES


def test_build_returns_a_fresh_dict_and_does_not_touch_the_live_one(env):
    live = dict(registry.AGENT_CAPABILITIES)
    env["PROD_GEMINI_KEY_3"] = "x"
    built = registry.build_agent_capabilities()
    assert "PROD_GEMINI_KEY_3" in built
    assert registry.AGENT_CAPABILITIES == live


# ---------------------------------------------------------------------------
# Everything else in the module is untouched
# ---------------------------------------------------------------------------

def test_the_other_public_names_are_still_there():
    for name in ("REAL_ACTION_ROLES", "ROLE_ALIASES", "get_role_prompt", "add_role_prompt", "resolve_role",
                 "resolve", "REGISTRY", "list_known_roles", "ROLE_PROMPTS_SEED"):
        assert hasattr(registry, name), name


def test_the_registry_module_no_longer_names_a_retired_key():
    source = (BACKEND / "eo" / "registry.py").read_text(encoding="utf-8")
    start = source.index("def build_agent_capabilities")
    end = source.index("ROLE_PROMPTS_KEY")
    block = source[start:end]
    for needle in ("GROQ_API_KEY", "GEMINI_API_KEY", "OPENROUTER", "CLOUDFLARE", "MISTRAL", "HUGGINGFACE"):
        assert needle not in block, needle
