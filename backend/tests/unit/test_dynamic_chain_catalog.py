"""
tests/unit/test_dynamic_chain_catalog.py -- PV-10 of the provider consolidation.

eo/dynamic_chain.py's three public builders (build_fallback_chain,
build_fallback_chain_excluding, chain_step_for) keep their names and signatures
but are now built on the model catalog. ~32 agent modules call them, so what is
pinned here is the contract they rely on:

  * the chain of a role is its slot's preferred models followed by EVERY other
    catalog model exactly once (the tail rule, PD-11); the first step is the slot's
    preferred model; the chain spans at least two providers;
  * a step is {"provider", "model", "pool", "key_env", "effort_class"} and `key_env`
    is only a HINT (the pool's primary key);
  * build_fallback_chain_excluding clears the hint of every excluded step, never
    removes a step and is never empty;
  * chain_step_for accepts old and new key names;
  * the generic worker's private twins are thin wrappers, its Panel override is a
    preference (a resolved hint, first in the chain), and a stored plan's old key
    names are resolved when a paused run is resumed.

The invariants run once per role tag of tests/fixtures/registry_before.json (the
40 tags the old registry held). No test calls a provider.
"""
import json
import logging
import os
import pathlib
from unittest import mock

import pytest

from agents import generic_worker
from eo import dynamic_chain as dc
from eo import model_catalog as mc

BACKEND = pathlib.Path(__file__).resolve().parents[2]
BEFORE = json.loads((BACKEND / "tests" / "fixtures" / "registry_before.json").read_text(encoding="utf-8"))
ROLE_TAGS = sorted({tag for entry in BEFORE.values() for tag in entry["natural_roles"]})
STEP_FIELDS = {"provider", "model", "pool", "key_env", "effort_class"}
ALL_MODEL_IDS = sorted(spec["id"] for spec in mc.MODELS.values())


def _clean_env():
    return {
        name: value for name, value in os.environ.items()
        if not name.startswith(("PROD_", "DEV_")) and name not in {"MINIME_USE_DEV_KEYS", "PERPLEXITY_API_KEY"}
    }


@pytest.fixture(autouse=True)
def env(monkeypatch):
    """No key variable from the developer's shell, a fresh warn-once set, and a
    configured production setup: two Groq-120b keys and one key for each other
    pool."""
    with mock.patch.dict(os.environ, _clean_env(), clear=True):
        os.environ.update({
            "PROD_GROQ_120B_KEY_1": "x", "PROD_GROQ_120B_KEY_2": "x",
            "PROD_GROQ_20B_KEY_1": "x", "PROD_GEMINI_KEY_1": "x", "PROD_ANTHROPIC_KEY_1": "x",
        })
        monkeypatch.setattr(mc, "_WARNED", set())
        yield os.environ


def _configured_keys():
    return [name for pool in mc.POOLS for name in mc.pool_keys(pool)]


def _identity(chain):
    return [(s["provider"], s["model"]) for s in chain]


# ---------------------------------------------------------------------------
# PROVIDER_DEFAULT_MODEL
# ---------------------------------------------------------------------------

def test_provider_default_model_is_read_from_the_catalog():
    assert dc.PROVIDER_DEFAULT_MODEL == {
        "groq": "openai/gpt-oss-120b",
        "gemini": "gemini-3.1-flash-lite",
        "anthropic": "claude-haiku-5-5",
    }


# ---------------------------------------------------------------------------
# build_fallback_chain: the invariants, once per role tag
# ---------------------------------------------------------------------------

def test_the_fixture_has_the_old_role_tags():
    assert len(ROLE_TAGS) == 40


@pytest.mark.parametrize("role", ROLE_TAGS)
def test_chain_invariants_hold_for_every_old_role_tag(role):
    chain = dc.build_fallback_chain(role)
    slot = mc.slot_for_role(role)

    assert chain, "the chain is never empty"
    # the tail rule: every catalog model exactly once
    assert sorted(s["model"] for s in chain) == ALL_MODEL_IDS
    # the first step is the slot's preferred model, the slot's own models lead
    own = [mc.MODELS[k]["id"] for k in mc.SLOTS[slot]]
    assert chain[0]["model"] == own[0]
    assert [s["model"] for s in chain[:len(own)]] == own
    # cross-provider redundancy (the old "cross-org" intent)
    assert len({s["provider"] for s in chain}) >= 2
    # the step shape: five fields, the hint is the pool's primary key
    for step in chain:
        assert set(step) == STEP_FIELDS
        assert step["key_env"] == mc.primary_key(step["pool"])
        assert step["effort_class"] in mc.EFFORT_CLASSES

    # excluding every configured key: not empty, same steps, no hint left
    excluded = dc.build_fallback_chain_excluding(role, _configured_keys())
    assert excluded
    assert _identity(excluded) == _identity(chain)
    assert all("key_env" not in step for step in excluded)
    assert all(step.get("key_env") is None for step in excluded)


def test_every_step_is_a_fresh_dict_so_callers_may_edit_it():
    first = dc.build_fallback_chain("report_writer")
    first[0]["key_env"] = "SOMETHING_ELSE"
    first[0]["timeout"] = 3
    again = dc.build_fallback_chain("report_writer")
    assert again[0]["key_env"] == "PROD_GROQ_120B_KEY_1"
    assert "timeout" not in again[0]


def test_effort_class_follows_the_slot_and_a_role_override(monkeypatch):
    monkeypatch.setitem(mc.ROLE_TO_SLOT, "r_fast", "fast")
    monkeypatch.setitem(mc.ROLE_TO_SLOT, "r_work", "work")
    monkeypatch.setitem(mc.ROLE_TO_SLOT, "r_code", "code")
    monkeypatch.setitem(mc.ROLE_TO_SLOT, "r_vote", "vote-b")
    assert {s["effort_class"] for s in dc.build_fallback_chain("r_fast")} == {"light"}
    assert {s["effort_class"] for s in dc.build_fallback_chain("r_work")} == {"standard"}
    assert {s["effort_class"] for s in dc.build_fallback_chain("r_code")} == {"heavy"}
    assert {s["effort_class"] for s in dc.build_fallback_chain("r_vote")} == {"heavy"}
    # ROLE_EFFORT_CLASS beats the slot
    monkeypatch.setitem(mc.ROLE_EFFORT_CLASS, "r_work", "heavy")
    assert {s["effort_class"] for s in dc.build_fallback_chain("r_work")} == {"heavy"}
    assert {s["effort_class"] for s in dc.build_fallback_chain_excluding("r_work", [])} == {"heavy"}


def test_the_slot_decides_the_order(monkeypatch):
    monkeypatch.setitem(mc.ROLE_TO_SLOT, "r_fast", "fast")
    monkeypatch.setitem(mc.ROLE_TO_SLOT, "r_code", "code")
    assert dc.build_fallback_chain("r_fast")[0]["model"] == "openai/gpt-oss-20b"
    assert dc.build_fallback_chain("r_fast")[0]["pool"] == "groq-20b"
    assert dc.build_fallback_chain("r_code")[0]["model"] == "claude-haiku-5-5"
    assert dc.build_fallback_chain("r_code")[0]["pool"] == "anthropic"


def test_an_unknown_role_runs_on_the_work_slot_with_one_warning_and_never_raises(caplog):
    with caplog.at_level(logging.WARNING, logger="eo.model_catalog"):
        first = dc.build_fallback_chain("no_such_role_at_all")
        second = dc.build_fallback_chain("no_such_role_at_all")
        excluding = dc.build_fallback_chain_excluding("no_such_role_at_all", {"PROD_GROQ_120B_KEY_1"})
    assert _identity(first) == _identity(second) == _identity(excluding)
    assert [s["model"] for s in first][:3] == [mc.MODELS[k]["id"] for k in mc.SLOTS["work"]]
    warnings = [r for r in caplog.records if "no_such_role_at_all" in r.getMessage()]
    assert len(warnings) == 1


@pytest.mark.parametrize("role", [None, 7, "", ["a"], {"a": 1}])
def test_a_role_that_is_not_a_name_still_gets_the_work_chain(role):
    assert _identity(dc.build_fallback_chain(role)) == _identity(mc.slot_chain("work"))


def test_max_steps_keeps_the_leading_steps():
    full = dc.build_fallback_chain("report_writer")
    assert dc.build_fallback_chain("report_writer", max_steps=None) == full
    assert dc.build_fallback_chain("report_writer", max_steps=2) == full[:2]
    assert dc.build_fallback_chain("report_writer", max_steps=99) == full
    assert dc.build_fallback_chain("report_writer", max_steps=0) == []
    assert dc.build_fallback_chain("report_writer", max_steps=-3) == []


def test_quota_status_is_accepted_and_ignored():
    full = dc.build_fallback_chain("report_writer")
    for quota in ({}, {"PROD_GROQ_120B_KEY_1": {"cooling_down": True, "pct": 1.0}}, {"junk": 1}):
        assert dc.build_fallback_chain("report_writer", quota) == full
        assert dc.build_fallback_chain("report_writer", quota_status=quota, max_steps=3) == full[:3]
        assert _identity(dc.build_fallback_chain_excluding("report_writer", [], quota_status=quota)) == _identity(full)


def test_the_builders_make_no_quota_snapshot_call():
    """quota_status used to be fetched from Redis when it was not passed."""
    with mock.patch("eo.quota_sentinel.get_quota_snapshot",
                    side_effect=AssertionError("must not be called")):
        dc.build_fallback_chain("report_writer")
        dc.build_fallback_chain_excluding("report_writer", ["PROD_GROQ_120B_KEY_1"])


def test_with_dev_keys_every_hint_is_the_dev_key(env):
    env.update({"MINIME_USE_DEV_KEYS": "1", "DEV_GROQ_API_KEY": "x", "DEV_GEMINI_API_KEY": "x",
                "DEV_ANTHROPIC_API_KEY": "x"})
    expected = {"groq-120b": "DEV_GROQ_API_KEY", "groq-20b": "DEV_GROQ_API_KEY",
                "gemini": "DEV_GEMINI_API_KEY", "anthropic": "DEV_ANTHROPIC_API_KEY"}
    for role in ("report_writer", "implementer", "no_such_role"):
        for step in dc.build_fallback_chain(role):
            assert step["key_env"] == expected[step["pool"]]
    # the dev key is a key of its pool for chain_step_for too
    assert dc.chain_step_for("DEV_GEMINI_API_KEY")["pool"] == "gemini"
    assert dc.chain_step_for("DEV_ANTHROPIC_API_KEY")["model"] == "claude-haiku-5-5"


# ---------------------------------------------------------------------------
# build_fallback_chain_excluding
# ---------------------------------------------------------------------------

def test_excluding_clears_only_the_excluded_hints_and_keeps_every_step():
    plain = dc.build_fallback_chain("report_writer")
    chain = dc.build_fallback_chain_excluding("report_writer", {"PROD_GEMINI_KEY_1"})
    assert _identity(chain) == _identity(plain)
    for step, original in zip(chain, plain):
        if original["pool"] == "gemini":
            assert "key_env" not in step
            assert {k: v for k, v in step.items()} == {k: v for k, v in original.items() if k != "key_env"}
        else:
            assert step == original


def test_excluding_a_key_that_is_not_the_hint_changes_nothing():
    """The hint of the pool is its primary key; excluding KEY_2 leaves it alone."""
    plain = dc.build_fallback_chain("report_writer")
    assert dc.build_fallback_chain_excluding("report_writer", {"PROD_GROQ_120B_KEY_2"}) == plain
    assert dc.build_fallback_chain_excluding("report_writer", None) == plain
    assert dc.build_fallback_chain_excluding("report_writer", []) == plain


def test_excluding_resolves_legacy_names():
    chain = dc.build_fallback_chain_excluding("report_writer", {"GROQ_API_KEY_7"})
    cleared = [s["model"] for s in chain if "key_env" not in s]
    assert cleared == ["openai/gpt-oss-120b"]          # the work slot's Groq pool
    chain = dc.build_fallback_chain_excluding("report_writer", ["GEMINI_API_KEY_14", "ANTHROPIC_API_KEY"])
    assert sorted(s["pool"] for s in chain if "key_env" not in s) == ["anthropic", "gemini"]


def test_excluding_accepts_odd_input_without_raising():
    plain = dc.build_fallback_chain("report_writer")
    for odd in ("NOT_A_KEY", ["NOT_A_KEY", 7, None], iter(["NOT_A_KEY"]), {None}, "PROD_NOPE_KEY_1"):
        assert dc.build_fallback_chain_excluding("report_writer", odd) == plain
    # a lone string is one name, not a set of letters
    chain = dc.build_fallback_chain_excluding("report_writer", "PROD_ANTHROPIC_KEY_1")
    assert [s["pool"] for s in chain if "key_env" not in s] == ["anthropic"]


def test_a_cleared_step_can_still_be_run_by_the_old_engine():
    """Until PV-14 the retry engine reads step["key_env"]: a cleared hint must give
    back the pool's primary key through the catalog (and the input stays as it was)."""
    from utils import llm_client

    cleared = dc.build_fallback_chain_excluding("report_writer", ["PROD_GROQ_120B_KEY_1"])[0]
    assert "key_env" not in cleared
    runnable = llm_client._step_with_key_hint(cleared)
    assert runnable["key_env"] == "PROD_GROQ_120B_KEY_1"
    assert "key_env" not in cleared                       # not mutated
    assert llm_client._step_with_key_hint(runnable) is runnable   # a hinted step is untouched
    assert llm_client._step_with_key_hint({"provider": "mystery", "model": "m"}) == {"provider": "mystery", "model": "m"}


def test_concurrency_gate_identifies_a_cleared_step_by_its_pool_key():
    from eo import concurrency_gate

    cleared = dc.build_fallback_chain_excluding("report_writer", ["PROD_GROQ_120B_KEY_1"])[0]
    assert concurrency_gate._candidate_identity(cleared) == ("groq", "PROD_GROQ_120B_KEY_1", "openai/gpt-oss-120b")
    hinted = dc.build_fallback_chain("report_writer")[0]
    assert concurrency_gate._candidate_identity(hinted) == ("groq", "PROD_GROQ_120B_KEY_1", "openai/gpt-oss-120b")


# ---------------------------------------------------------------------------
# chain_step_for
# ---------------------------------------------------------------------------

def test_an_old_groq_name_is_a_groq_120b_step_with_the_pool_hint():
    step = dc.chain_step_for("GROQ_API_KEY_9")
    assert step == {"provider": "groq", "model": "openai/gpt-oss-120b", "pool": "groq-120b",
                    "key_env": mc.primary_key("groq-120b"), "effort_class": "standard"}
    assert set(step) == STEP_FIELDS


def test_a_new_name_keeps_its_own_number_as_the_hint():
    assert dc.chain_step_for("PROD_GROQ_120B_KEY_2")["key_env"] == "PROD_GROQ_120B_KEY_2"
    step = dc.chain_step_for("PROD_GROQ_20B_KEY_1")
    assert (step["model"], step["pool"]) == ("openai/gpt-oss-20b", "groq-20b")
    # numbers need not be configured: a name of the pool is a name of the pool
    assert dc.chain_step_for("PROD_GEMINI_KEY_7")["key_env"] == "PROD_GEMINI_KEY_7"


def test_old_gemini_and_anthropic_names_map_to_their_own_pool():
    gem = dc.chain_step_for("GEMINI_API_KEY_14")
    assert (gem["provider"], gem["model"], gem["pool"]) == ("gemini", "gemini-3.1-flash-lite", "gemini")
    ant = dc.chain_step_for("ANTHROPIC_API_KEY")
    assert (ant["provider"], ant["model"], ant["pool"]) == ("anthropic", "claude-haiku-5-5", "anthropic")
    assert gem["key_env"] == "PROD_GEMINI_KEY_1" and ant["key_env"] == "PROD_ANTHROPIC_KEY_1"


@pytest.mark.parametrize("retired", [
    "CLOUDFLARE_API_KEY_3", "CLOUDFLARE_ACCOUNT_ID_2", "MISTRAL_API_KEY_4", "OPENROUTER_API_KEY_9",
    "HUGGINGFACE_API_KEY_6", "EO_PANEL_OPENROUTER_KEY",
])
def test_a_retired_provider_name_returns_the_default_step_and_warns(retired, caplog):
    with caplog.at_level(logging.WARNING, logger="eo.model_catalog"):
        step = dc.chain_step_for(retired)
    assert step == mc.slot_chain(mc.DEFAULT_SLOT)[0]
    assert any(retired in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("bad", ["NOT_A_KEY", "", "PROD_NOPE_KEY_1", "PERPLEXITY_API_KEY", None, 7, ["GROQ_API_KEY"]])
def test_an_unknown_name_raises_key_error(bad):
    with pytest.raises(KeyError):
        dc.chain_step_for(bad)


def test_a_stored_step_of_a_retired_model_resolves_to_its_slot_primary_step():
    """The same promise one level down (catalog), pinned here because PV-10 is
    where stored steps meet the new chains."""
    for model, provider in (("qwen/qwen3.6-27b", "groq"), ("mistral-medium-latest", "mistral"),
                            ("openrouter/free", "openrouter"),
                            ("@cf/meta/llama-3.3-70b-instruct-fp8-fast", "cloudflare")):
        stored = {"provider": provider, "model": model, "key_env": "GROQ_API_KEY"}
        assert mc.resolve_legacy_step(stored, slot="work") == dc.build_fallback_chain("report_writer")[0]
        assert mc.resolve_legacy_step(stored, slot="fast")["model"] == "openai/gpt-oss-20b"


# ---------------------------------------------------------------------------
# generic_worker: thin wrappers, the Panel override, a resumed plan
# ---------------------------------------------------------------------------

def test_the_generic_worker_twins_are_thin_wrappers():
    for key in ("GROQ_API_KEY_9", "PROD_GEMINI_KEY_1", "CLOUDFLARE_API_KEY_3"):
        assert generic_worker._chain_step_for(key) == dc.chain_step_for(key)
    with pytest.raises(KeyError):
        generic_worker._chain_step_for("NOT_A_KEY")
    full = dc.build_fallback_chain("report_writer")
    assert generic_worker._build_fallback_chain("report_writer", {}, max_steps=None) == full
    assert generic_worker._build_fallback_chain("report_writer", {}, max_steps=2) == full[:2]
    # the old default of three accounts deep is kept
    assert generic_worker._build_fallback_chain("report_writer", {}) == full[:generic_worker.MAX_CHAIN_STEPS]


@pytest.fixture
def worker(monkeypatch, mock_llm):
    monkeypatch.setattr(generic_worker, "get_role_prompt", lambda role, user_id=None: f"You are the {role}.")
    monkeypatch.setattr(generic_worker.conversation_memory, "get_full_context", lambda session_id: "")
    mock_llm.set_json_response({"ok": True})

    def run(**kwargs):
        generic_worker.run(role=kwargs.pop("role", "report_writer"), task_text="do it", input_keys=[],
                           session_id="s", include_conversation_context=False, **kwargs)
        return mock_llm.mock.call_args.kwargs["chain"]
    return run


def test_run_without_an_override_uses_the_whole_slot_chain(worker):
    chain = worker()
    assert chain == dc.build_fallback_chain("report_writer")
    assert sorted(s["model"] for s in chain) == ALL_MODEL_IDS       # the tail is not cut to three


def test_a_panel_override_is_a_preference_first_in_the_chain_not_a_pin(worker):
    chain = worker(key_override="PROD_GEMINI_KEY_1")
    plain = dc.build_fallback_chain("report_writer")
    assert chain[0]["model"] == "gemini-3.1-flash-lite" and chain[0]["key_env"] == "PROD_GEMINI_KEY_1"
    # every model is still reachable, each exactly once (the preferred one is not repeated)
    assert sorted(s["model"] for s in chain) == ALL_MODEL_IDS
    assert [s["model"] for s in chain[1:]] == [s["model"] for s in plain if s["model"] != "gemini-3.1-flash-lite"]


def test_an_old_override_name_is_resolved_for_the_slot_of_the_role(worker, monkeypatch):
    chain = worker(key_override="GROQ_API_KEY_7")
    assert (chain[0]["model"], chain[0]["key_env"]) == ("openai/gpt-oss-120b", "PROD_GROQ_120B_KEY_1")
    # in the fast slot the same old name means the Groq-20b pool
    monkeypatch.setitem(mc.ROLE_TO_SLOT, "quick_role", "fast")
    chain = worker(role="quick_role", key_override="GROQ_API_KEY_7")
    assert (chain[0]["model"], chain[0]["key_env"]) == ("openai/gpt-oss-20b", "PROD_GROQ_20B_KEY_1")
    assert chain[0]["effort_class"] == "light"
    # a list of names: the first one is the preference
    chain = worker(key_override=["GEMINI_API_KEY_3", "GROQ_API_KEY"])
    assert chain[0]["model"] == "gemini-3.1-flash-lite"


def test_an_unknown_override_name_still_fails_loudly(worker):
    with pytest.raises(KeyError):
        worker(key_override="NOT_A_KEY")


def test_a_caller_reserved_chain_is_used_as_given(worker):
    mine = [{"provider": "groq", "model": "openai/gpt-oss-120b", "key_env": "PROD_GROQ_120B_KEY_2"}]
    assert worker(chain_override=mine) is mine


def test_resuming_a_paused_run_resolves_the_stored_key_names(mock_llm, fake_bus, monkeypatch):
    """A run paused before the registry shrank holds old names in its snapshot.
    resume_graph() is the one place they come back from storage: what the executor
    then hands to the agent as `key_override` must already be a catalog key."""
    from eo import executor
    from eo.registry import resolve_role
    from memory.bus import read as bus_read

    monkeypatch.setattr(generic_worker, "get_role_prompt", lambda role, user_id=None: f"You are the {role}.")
    monkeypatch.setattr(generic_worker.conversation_memory, "get_full_context", lambda session_id: "")
    mock_llm.set_sequence(["first draft", "final version"])

    handed_over = {}
    real_resolve = executor.resolve

    def spy_resolve(name):
        fn = real_resolve(name)
        if name != "generic_worker":
            return fn

        def wrapper(**kwargs):
            handed_over[kwargs["role"]] = kwargs.get("key_override")
            return fn(**kwargs)
        return wrapper
    monkeypatch.setattr(executor, "resolve", spy_resolve)

    role_names = ["writer", "editor"]
    agent_names = [resolve_role(r) for r in role_names]
    paused = executor.execute_graph(
        agent_names, role_names=role_names, task_text="write", session_id="pv10-resume", path="adaptive",
        approval_roles={"writer"}, key_overrides={"editor": "GEMINI_API_KEY_14"})
    assert paused["paused_at_role"] == "writer"
    # the snapshot keeps the stored (old) name; nothing has dispatched the editor yet
    assert bus_read("paused_execution:pv10-resume")["key_overrides"] == {"editor": "GEMINI_API_KEY_14"}
    assert "editor" not in handed_over

    result = executor.resume_graph("pv10-resume", {"action": "approve"})

    assert result["editor"]["text"] == "final version"
    assert handed_over["editor"] == "PROD_GEMINI_KEY_1"
    editor_chain = mock_llm.mock.call_args_list[-1].kwargs["chain"]
    assert (editor_chain[0]["model"], editor_chain[0]["key_env"]) == ("gemini-3.1-flash-lite", "PROD_GEMINI_KEY_1")
