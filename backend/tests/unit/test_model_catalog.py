"""
tests/unit/test_model_catalog.py -- PV-01 of the provider consolidation.

eo/model_catalog.py is pure data plus pure functions: the one place that names
a model, a provider, a key pool, a preferred order, an effort level or a
production key variable. These tests pin its contract so PV-02 onward can
build on it without re-checking it:

  * the catalog is internally consistent (slots -> models -> pools -> providers);
  * the tail rule: every slot's chain ends with EVERY catalog model exactly once;
  * an unknown role never raises, it runs on `work` with one warning;
  * key lookup returns NAMES in numeric order, ignores blanks, and switches to
    the single dev key under MINIME_USE_DEV_KEYS=1;
  * every example in guide Appendix B maps as listed, and a typo raises;
  * the module holds no key value, reads no production key by literal name
    anywhere in the backend, and imports only the standard library.

No test calls a provider. Environment variables are cleared by an autouse
fixture, so the results do not depend on the developer's own .env.
"""
import ast
import logging
import os
import pathlib
import re

import pytest

from eo import model_catalog as mc

BACKEND = pathlib.Path(__file__).resolve().parents[2]
CATALOG_SOURCE = (BACKEND / "eo" / "model_catalog.py").read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """No key variable leaks in from the developer's shell or .env, and every
    test starts with an empty warn-once memory."""
    for name in list(os.environ):
        if name.startswith(("PROD_", "DEV_")) or name in {"MINIME_USE_DEV_KEYS", "PERPLEXITY_API_KEY"}:
            monkeypatch.delenv(name)
    monkeypatch.setattr(mc, "_WARNED", set())


# ---------------------------------------------------------------------------
# Internal consistency
# ---------------------------------------------------------------------------

def test_every_slot_entry_is_a_real_model_without_duplicates():
    assert set(mc.SLOTS) == {"fast", "work", "code", "long", "vote-a", "vote-b", "vote-c"}
    for slot, models in mc.SLOTS.items():
        assert models, slot
        assert len(models) == len(set(models)), f"{slot} lists a model twice"
        for key in models:
            assert key in mc.MODELS, f"slot {slot} names unknown model {key!r}"
    assert mc.DEFAULT_SLOT in mc.SLOTS


def test_every_model_has_a_pool_and_a_provider_that_agree():
    for key, model in mc.MODELS.items():
        assert model["pool"] in mc.POOLS, key
        assert model["provider"] in mc.PROVIDERS, key
        assert mc.POOLS[model["pool"]]["provider"] == model["provider"], key
    for name, pool in mc.POOLS.items():
        assert pool["provider"] in mc.PROVIDERS, name
        assert pool["key_prefix"].endswith("_KEY_"), name


def test_models_are_pinned_to_the_four_exact_ids():
    ids = {key: model["id"] for key, model in mc.MODELS.items()}
    assert ids == {
        "gpt-oss-120b": "openai/gpt-oss-120b",
        "gpt-oss-20b": "openai/gpt-oss-20b",
        "haiku-5-5": "claude-haiku-5-5",
        "gemini-3-1-flash-lite": "gemini-3.1-flash-lite",
    }
    for model_id in ids.values():
        assert "latest" not in model_id and "free" not in model_id  # guide rule 3


def test_providers_and_pools_match_the_guide():
    assert {name: spec["kind"] for name, spec in mc.PROVIDERS.items()} == {
        "groq": "openai_compat",
        "gemini": "openai_compat",
        "anthropic": "anthropic",
        "perplexity": "search",
    }
    assert {name: (p["key_prefix"], p["dev_key_env"]) for name, p in mc.POOLS.items()} == {
        "groq-120b": ("PROD_GROQ_120B_KEY_", "DEV_GROQ_API_KEY"),
        "groq-20b": ("PROD_GROQ_20B_KEY_", "DEV_GROQ_API_KEY"),
        "gemini": ("PROD_GEMINI_KEY_", "DEV_GEMINI_API_KEY"),
        "anthropic": ("PROD_ANTHROPIC_KEY_", "DEV_ANTHROPIC_API_KEY"),
    }


def test_slot_preferred_orders_match_the_guide():
    assert mc.SLOTS["fast"] == ["gpt-oss-20b", "gemini-3-1-flash-lite", "gpt-oss-120b"]
    assert mc.SLOTS["work"] == ["gpt-oss-120b", "haiku-5-5", "gemini-3-1-flash-lite"]
    assert mc.SLOTS["code"] == ["haiku-5-5", "gpt-oss-120b", "gemini-3-1-flash-lite"]
    assert mc.SLOTS["long"] == ["gemini-3-1-flash-lite", "gpt-oss-120b"]
    # each vote slot starts with its own family, and the three differ
    assert [mc.SLOTS[s][0] for s in ("vote-a", "vote-b", "vote-c")] == [
        "gpt-oss-120b", "haiku-5-5", "gemini-3-1-flash-lite"]


def test_model_limits_are_sane_positive_numbers():
    for key, model in mc.MODELS.items():
        assert isinstance(model["max_output_tokens"], int) and model["max_output_tokens"] > 0, key
        assert model["max_output_tokens"] < model["context_window"], key
        assert isinstance(model["supports_json_mode"], bool), key


def test_constants():
    assert mc.LONG_PROMPT_EST_TOKENS == 75_000
    assert mc.ANTHROPIC_PROMPT_BILLING_THRESHOLD == 100_000
    # the estimate is rougher than Haiku's own count, so it must trip first
    assert mc.LONG_PROMPT_EST_TOKENS < mc.ANTHROPIC_PROMPT_BILLING_THRESHOLD


# ---------------------------------------------------------------------------
# Slots, the tail rule and chains
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("slot", sorted(mc.SLOTS))
def test_slot_chain_ends_with_every_catalog_model_exactly_once(slot):
    chain = mc.slot_chain(slot)
    ids = [step["model"] for step in chain]
    assert len(ids) == len(set(ids)), "a model appears twice"
    assert set(ids) == {m["id"] for m in mc.MODELS.values()}, "a model is missing"
    # the slot's own models come first, in their preferred order
    own = [mc.MODELS[key]["id"] for key in mc.SLOTS[slot]]
    assert ids[: len(own)] == own


@pytest.mark.parametrize("slot", sorted(mc.SLOTS))
def test_tail_models_are_the_other_models_in_fixed_catalog_order(slot):
    tail = mc.tail_models(slot)
    assert not set(tail) & set(mc.SLOTS[slot])
    assert set(tail) | set(mc.SLOTS[slot]) == set(mc.MODELS)
    assert tail == [key for key in mc.MODELS if key in tail]  # catalog order


def test_tail_models_unknown_slot_raises():
    with pytest.raises(KeyError):
        mc.tail_models("nope")
    with pytest.raises(KeyError):
        mc.slot_chain("nope")


def test_slot_chain_step_fields():
    step = mc.slot_chain("fast")[0]
    assert set(step) == {"provider", "model", "pool", "key_env", "effort_class"}
    assert step == {
        "provider": "groq",
        "model": "openai/gpt-oss-20b",
        "pool": "groq-20b",
        "key_env": "PROD_GROQ_20B_KEY_1",
        "effort_class": "light",
    }
    # the three fields every existing chain step carries are present on every step
    for slot in mc.SLOTS:
        for s in mc.slot_chain(slot):
            assert s["provider"] and s["model"] and s["key_env"]


def test_slot_chain_returns_fresh_dicts():
    first = mc.slot_chain("work")
    first[0]["model"] = "mutated"
    assert mc.slot_chain("work")[0]["model"] == "openai/gpt-oss-120b"


def test_slot_chain_key_env_is_the_first_configured_key_of_the_pool(monkeypatch):
    monkeypatch.setenv("PROD_GROQ_120B_KEY_2", "x")
    monkeypatch.setenv("PROD_ANTHROPIC_KEY_3", "x")
    by_model = {s["model"]: s["key_env"] for s in mc.slot_chain("work")}
    assert by_model["openai/gpt-oss-120b"] == "PROD_GROQ_120B_KEY_2"
    assert by_model["claude-haiku-5-5"] == "PROD_ANTHROPIC_KEY_3"
    assert by_model["gemini-3.1-flash-lite"] == "PROD_GEMINI_KEY_1"  # nothing set: the name only


def test_slot_chain_effort_class_follows_the_slot_and_a_role_override(monkeypatch):
    expected = {"fast": "light", "work": "standard", "long": "standard",
                "code": "heavy", "vote-a": "heavy", "vote-b": "heavy", "vote-c": "heavy"}
    for slot, cls in expected.items():
        assert {s["effort_class"] for s in mc.slot_chain(slot)} == {cls}
    monkeypatch.setitem(mc.ROLE_EFFORT_CLASS, "panel_role", "heavy")
    assert mc.slot_chain("work", role="panel_role")[0]["effort_class"] == "heavy"
    assert mc.slot_chain("work", role="other_role")[0]["effort_class"] == "standard"


def test_invalid_role_effort_override_is_ignored(monkeypatch):
    monkeypatch.setitem(mc.ROLE_EFFORT_CLASS, "typo_role", "huge")
    assert mc.effort_class("work", "typo_role") == "standard"


# ---------------------------------------------------------------------------
# Roles
# ---------------------------------------------------------------------------

def test_unknown_role_returns_work_and_warns_once(caplog):
    with caplog.at_level(logging.WARNING, logger="eo.model_catalog"):
        assert mc.slot_for_role("nope") == "work"
        assert mc.slot_for_role("nope") == "work"
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "nope" in warnings[0].getMessage()


def test_a_second_unknown_role_gets_its_own_warning(caplog):
    with caplog.at_level(logging.WARNING, logger="eo.model_catalog"):
        mc.slot_for_role("alpha")
        mc.slot_for_role("beta")
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 2


@pytest.mark.parametrize("role", [None, 5, "", ("a",), b"bytes", {"x": 1}])
def test_slot_for_role_never_raises_on_garbage(role):
    assert mc.slot_for_role(role) == "work"


def test_known_role_returns_its_slot_and_a_bad_mapping_falls_back(monkeypatch, caplog):
    monkeypatch.setitem(mc.ROLE_TO_SLOT, "reviewer", "code")
    monkeypatch.setitem(mc.ROLE_TO_SLOT, "broken", "no-such-slot")
    with caplog.at_level(logging.WARNING, logger="eo.model_catalog"):
        assert mc.slot_for_role("reviewer") == "code"
        assert mc.slot_for_role("broken") == "work"
    assert len(caplog.records) == 1  # only the broken mapping warned


# ---------------------------------------------------------------------------
# Keys
# ---------------------------------------------------------------------------

def test_pool_keys_are_names_in_numeric_order(monkeypatch):
    for n in (10, 2, 1):
        monkeypatch.setenv(f"PROD_GROQ_120B_KEY_{n}", "value")
    assert mc.pool_keys("groq-120b") == [
        "PROD_GROQ_120B_KEY_1", "PROD_GROQ_120B_KEY_2", "PROD_GROQ_120B_KEY_10"]


def test_pool_keys_ignore_blank_values_and_non_matching_names(monkeypatch):
    monkeypatch.setenv("PROD_GROQ_120B_KEY_1", "value")
    monkeypatch.setenv("PROD_GROQ_120B_KEY_2", "")
    monkeypatch.setenv("PROD_GROQ_120B_KEY_3", "   ")
    monkeypatch.setenv("PROD_GROQ_120B_KEY_X", "value")
    monkeypatch.setenv("PROD_GROQ_120B_KEY_4_OLD", "value")
    monkeypatch.setenv("XPROD_GROQ_120B_KEY_5", "value")
    assert mc.pool_keys("groq-120b") == ["PROD_GROQ_120B_KEY_1"]


def test_pools_do_not_bleed_into_each_other(monkeypatch):
    monkeypatch.setenv("PROD_GROQ_120B_KEY_1", "a")
    monkeypatch.setenv("PROD_GROQ_20B_KEY_1", "b")
    monkeypatch.setenv("PROD_GEMINI_KEY_1", "c")
    monkeypatch.setenv("PROD_ANTHROPIC_KEY_1", "d")
    assert mc.pool_keys("groq-120b") == ["PROD_GROQ_120B_KEY_1"]
    assert mc.pool_keys("groq-20b") == ["PROD_GROQ_20B_KEY_1"]
    assert mc.pool_keys("gemini") == ["PROD_GEMINI_KEY_1"]
    assert mc.pool_keys("anthropic") == ["PROD_ANTHROPIC_KEY_1"]


def test_pool_keys_unknown_pool_raises():
    with pytest.raises(KeyError):
        mc.pool_keys("groq")


def test_dev_keys_replace_the_whole_pool(monkeypatch):
    monkeypatch.setenv("PROD_GROQ_120B_KEY_1", "prod")
    monkeypatch.setenv("PROD_GROQ_120B_KEY_2", "prod")
    monkeypatch.setenv("DEV_GROQ_API_KEY", "dev")
    monkeypatch.setenv("MINIME_USE_DEV_KEYS", "1")
    assert mc.use_dev_keys() is True
    assert mc.pool_keys("groq-120b") == ["DEV_GROQ_API_KEY"]
    assert mc.pool_keys("groq-20b") == ["DEV_GROQ_API_KEY"]  # both Groq pools share the dev key
    assert mc.primary_key("groq-120b") == "DEV_GROQ_API_KEY"


def test_dev_mode_with_the_dev_key_unset_has_no_keys(monkeypatch):
    monkeypatch.setenv("PROD_GEMINI_KEY_1", "prod")
    monkeypatch.setenv("MINIME_USE_DEV_KEYS", "1")
    assert mc.pool_keys("gemini") == []
    assert mc.pool_keys("anthropic") == []  # the dev Anthropic key is optional
    assert mc.primary_key("gemini") == "PROD_GEMINI_KEY_1"  # still returns a name


@pytest.mark.parametrize("value", ["", "0", "true", "yes", "11", " 0 "])
def test_only_exactly_one_switches_on_dev_keys(monkeypatch, value):
    monkeypatch.setenv("MINIME_USE_DEV_KEYS", value)
    assert mc.use_dev_keys() is False


def test_dev_keys_flag_tolerates_surrounding_whitespace(monkeypatch):
    monkeypatch.setenv("MINIME_USE_DEV_KEYS", " 1 ")
    assert mc.use_dev_keys() is True


@pytest.mark.parametrize("pool", sorted(mc.POOLS))
def test_primary_key_returns_a_name_when_nothing_is_set(pool):
    assert mc.primary_key(pool) == mc.POOLS[pool]["key_prefix"] + "1"


def test_primary_key_is_the_first_configured_key(monkeypatch):
    monkeypatch.setenv("PROD_GEMINI_KEY_3", "x")
    monkeypatch.setenv("PROD_GEMINI_KEY_2", "x")
    assert mc.primary_key("gemini") == "PROD_GEMINI_KEY_2"


def test_api_key_returns_the_stripped_value_or_none(monkeypatch):
    assert mc.api_key("PROD_GEMINI_KEY_1") is None
    monkeypatch.setenv("PROD_GEMINI_KEY_1", "  secret-value \n")
    assert mc.api_key("PROD_GEMINI_KEY_1") == "secret-value"
    monkeypatch.setenv("PROD_GEMINI_KEY_2", "   ")
    assert mc.api_key("PROD_GEMINI_KEY_2") is None


def test_perplexity_key(monkeypatch):
    assert mc.perplexity_key() is None
    monkeypatch.setenv("PERPLEXITY_API_KEY", "value")
    assert mc.perplexity_key() == "value"


# ---------------------------------------------------------------------------
# Legacy key names (guide Appendix B)
# ---------------------------------------------------------------------------

_GROQ_OLD = ["GROQ_API_KEY", "GROQ_API_KEY_6", "GROQ_API_KEY_14", "GROQ_RESERVE_1", "GROQ_RESERVE_2",
             "SGA_GROQ_1", "SGA_GROQ_3", "EO_INSPECTOR_GROQ_KEY_1", "EO_INSPECTOR_GROQ_KEY_2"]
_OTHER_OLD = ["MISTRAL_API_KEY", "MISTRAL_API_KEY_2", "MISTRAL_API_KEY_10",
              "OPENROUTER_API_KEY_1", "OPENROUTER_API_KEY_9", "OPENROUTER_RESERVE_1", "OPENROUTER_RESERVE_3",
              "EO_PANEL_OPENROUTER_KEY", "CLOUDFLARE_API_KEY_1", "CLOUDFLARE_API_KEY_8",
              "CLOUDFLARE_ACCOUNT_ID_1", "CLOUDFLARE_ACCOUNT_ID_8",
              "CF_SCANNER_RESERVE_1_API_TOKEN", "CF_SCANNER_RESERVE_3_ACCOUNT_ID",
              "EO_PANEL_CLOUDFLARE_API_TOKEN", "EO_PANEL_CLOUDFLARE_ACCOUNT_ID",
              "HUGGINGFACE_API_KEY", "HUGGINGFACE_API_KEY_2", "HUGGINGFACE_API_KEY_10"]
_GEMINI_OLD = ["GEMINI_API_KEY", "GEMINI_API_KEY_1", "GEMINI_API_KEY_14", "GEMINI_API_KEY_18"]


def test_the_three_examples_in_the_guide():
    assert mc.resolve_legacy_key_env("GROQ_API_KEY_7", slot="fast") == "PROD_GROQ_20B_KEY_1"
    assert mc.resolve_legacy_key_env("GEMINI_API_KEY_14") == "PROD_GEMINI_KEY_1"
    assert mc.resolve_legacy_key_env("CLOUDFLARE_API_KEY_3", slot="code") == "PROD_ANTHROPIC_KEY_1"


@pytest.mark.parametrize("name", _GROQ_OLD)
@pytest.mark.parametrize("slot, pool_name", [
    (None, "PROD_GROQ_120B_KEY_1"),     # no slot -> groq-120b
    ("fast", "PROD_GROQ_20B_KEY_1"),    # gpt-oss-20b is first in `fast`
    ("work", "PROD_GROQ_120B_KEY_1"),
    ("code", "PROD_GROQ_120B_KEY_1"),   # haiku is first, the first GROQ model is gpt-oss-120b
    ("long", "PROD_GROQ_120B_KEY_1"),
    ("vote-b", "PROD_GROQ_120B_KEY_1"),
])
def test_old_groq_names_map_to_the_groq_pool_of_the_slot(name, slot, pool_name):
    assert mc.resolve_legacy_key_env(name, slot) == pool_name


@pytest.mark.parametrize("name", _GEMINI_OLD)
@pytest.mark.parametrize("slot", [None, "fast", "code"])
def test_old_gemini_names_always_map_to_the_gemini_pool(name, slot):
    assert mc.resolve_legacy_key_env(name, slot) == "PROD_GEMINI_KEY_1"


def test_old_anthropic_name_maps_to_the_anthropic_pool():
    assert mc.resolve_legacy_key_env("ANTHROPIC_API_KEY") == "PROD_ANTHROPIC_KEY_1"
    assert mc.resolve_legacy_key_env("ANTHROPIC_API_KEY", slot="fast") == "PROD_ANTHROPIC_KEY_1"


@pytest.mark.parametrize("name", _OTHER_OLD)
@pytest.mark.parametrize("slot, expected", [
    (None, "PROD_GROQ_120B_KEY_1"),
    ("fast", "PROD_GROQ_20B_KEY_1"),
    ("work", "PROD_GROQ_120B_KEY_1"),
    ("code", "PROD_ANTHROPIC_KEY_1"),
    ("long", "PROD_GEMINI_KEY_1"),
])
def test_other_retired_names_map_to_the_pool_of_the_first_model_of_the_slot(name, slot, expected):
    assert mc.resolve_legacy_key_env(name, slot) == expected


def test_other_retired_names_log_a_warning(caplog):
    with caplog.at_level(logging.WARNING, logger="eo.model_catalog"):
        mc.resolve_legacy_key_env("CLOUDFLARE_API_KEY_3", slot="code")
    assert len([r for r in caplog.records if "CLOUDFLARE_API_KEY_3" in r.getMessage()]) == 1


@pytest.mark.parametrize("name", [
    "PROD_GROQ_120B_KEY_1", "PROD_GROQ_120B_KEY_2", "PROD_GROQ_20B_KEY_7", "PROD_GEMINI_KEY_3",
    "PROD_ANTHROPIC_KEY_1", "PROD_ANTHROPIC_KEY_12",
    "DEV_GROQ_API_KEY", "DEV_GEMINI_API_KEY", "DEV_ANTHROPIC_API_KEY", "PERPLEXITY_API_KEY",
])
@pytest.mark.parametrize("slot", [None, "fast", "code"])
def test_new_names_come_back_unchanged_even_when_not_configured(name, slot):
    assert mc.resolve_legacy_key_env(name, slot) == name


@pytest.mark.parametrize("name", [
    "GROQ_APY_KEY",            # the guide's own typo example
    "groq_api_key",            # case matters
    "", " ", None, 7, ["GROQ_API_KEY"],
    "GROQ_API_KEY_", "GROQ_API_KEY_x", "GROQ_API_KEY_7_OLD", "GROQ_API_KEY_7 ",
    "GEMINI_API_KEY_", "PROD_GROQ_120B_KEY_", "PROD_GROQ_120B_KEY_x", "PROD_GROQ_KEY_1",
    "DEV_GROQ_KEY", "TAVILY_API_KEY", "EXA_API_KEY", "DIGIKEY_CLIENT_ID",
    "CF_SCANNER_RESERVE_1", "CLOUDFLARE_API_TOKEN_1", "OPENROUTER_API_KEY",
])
def test_anything_else_raises_key_error(name):
    with pytest.raises(KeyError):
        mc.resolve_legacy_key_env(name)


def test_legacy_names_resolve_to_a_configured_key_when_there_is_one(monkeypatch):
    monkeypatch.setenv("PROD_GROQ_20B_KEY_2", "x")
    monkeypatch.setenv("PROD_GROQ_20B_KEY_5", "x")
    assert mc.resolve_legacy_key_env("GROQ_API_KEY_7", slot="fast") == "PROD_GROQ_20B_KEY_2"
    monkeypatch.setenv("MINIME_USE_DEV_KEYS", "1")
    monkeypatch.setenv("DEV_GROQ_API_KEY", "dev")
    assert mc.resolve_legacy_key_env("GROQ_API_KEY_7", slot="fast") == "DEV_GROQ_API_KEY"


def test_an_unknown_slot_is_treated_like_no_slot():
    assert mc.resolve_legacy_key_env("GROQ_API_KEY_7", slot="no-such-slot") == "PROD_GROQ_120B_KEY_1"


@pytest.mark.parametrize("name", _GROQ_OLD + _GEMINI_OLD + _OTHER_OLD + ["ANTHROPIC_API_KEY"])
def test_a_legacy_name_never_resolves_to_a_legacy_name(name):
    result = mc.resolve_legacy_key_env(name, slot="code")
    assert re.match(r"^(PROD_[A-Z0-9_]+_KEY_[0-9]+|DEV_[A-Z_]+)$", result), result


# ---------------------------------------------------------------------------
# Legacy chain steps
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("provider, model", [
    ("groq", "qwen/qwen3.6-27b"),
    ("mistral", "mistral-medium-latest"),
    ("cloudflare", "@cf/meta/llama-3.3-70b-instruct-fp8-fast"),
    ("openrouter", "openrouter/free"),
    ("huggingface", "openai/gpt-oss-120b:fastest"),
    ("groq", "llama-3.3-70b-versatile"),
])
def test_a_step_outside_the_catalog_becomes_the_primary_step_of_the_slot(provider, model, caplog):
    stored = {"provider": provider, "model": model, "key_env": "GROQ_API_KEY_7"}
    with caplog.at_level(logging.WARNING, logger="eo.model_catalog"):
        assert mc.resolve_legacy_step(stored, slot="fast") == mc.slot_chain("fast")[0]
        assert mc.resolve_legacy_step(stored) == mc.slot_chain("work")[0]
        assert mc.resolve_legacy_step(stored, slot="no-such-slot") == mc.slot_chain("work")[0]
    assert len([r for r in caplog.records if model in r.getMessage()]) == 1  # one warning, not three
    assert stored == {"provider": provider, "model": model, "key_env": "GROQ_API_KEY_7"}  # input untouched


def test_a_cloudflare_shaped_step_does_not_carry_its_account_fields_over():
    stored = {"provider": "cloudflare", "model": "@cf/meta/llama-3.3-70b-instruct-fp8-fast",
              "account_id_env": "CLOUDFLARE_ACCOUNT_ID_4", "token_env": "CLOUDFLARE_API_KEY_4"}
    new = mc.resolve_legacy_step(stored, slot="work")
    assert "account_id_env" not in new and "token_env" not in new
    assert new == mc.slot_chain("work")[0]


def test_per_call_options_carry_over_a_replaced_step_where_they_still_apply():
    stored = {"provider": "mistral", "model": "mistral-large-latest", "key_env": "MISTRAL_API_KEY",
              "timeout": 12.5, "json_mode": True, "max_tokens": 200_000}
    new = mc.resolve_legacy_step(stored, slot="work")        # primary: gpt-oss-120b, supports json
    assert new["timeout"] == 12.5
    assert new["json_mode"] is True
    assert new["max_tokens"] == 65_536                       # capped at the new model's limit
    code = mc.resolve_legacy_step(stored, slot="code")       # primary: Haiku, no json_mode
    assert "json_mode" not in code
    assert code["max_tokens"] == 128_000
    small = mc.resolve_legacy_step({**stored, "max_tokens": 1500}, slot="work")
    assert small["max_tokens"] == 1500                       # under the limit: unchanged


@pytest.mark.parametrize("bad", [0, -5, None, "800", 2.5, True])
def test_a_bad_max_tokens_is_dropped_not_copied(bad):
    new = mc.resolve_legacy_step({"provider": "mistral", "model": "x", "max_tokens": bad}, slot="work")
    assert "max_tokens" not in new


def test_a_catalog_step_keeps_its_fields_and_gets_a_valid_key_env():
    stored = {"provider": "groq", "model": "openai/gpt-oss-120b", "key_env": "GROQ_API_KEY_7",
              "max_tokens": 4000, "json_mode": True, "timeout": 30}
    new = mc.resolve_legacy_step(stored)
    assert new == {**stored, "key_env": "PROD_GROQ_120B_KEY_1", "pool": "groq-120b"}
    assert stored["key_env"] == "GROQ_API_KEY_7"             # input untouched


def test_a_valid_key_hint_is_kept_even_if_that_key_is_not_configured():
    stored = {"provider": "groq", "model": "openai/gpt-oss-120b", "key_env": "PROD_GROQ_120B_KEY_2"}
    assert mc.resolve_legacy_step(stored)["key_env"] == "PROD_GROQ_120B_KEY_2"
    dev = {"provider": "gemini", "model": "gemini-3.1-flash-lite", "key_env": "DEV_GEMINI_API_KEY"}
    assert mc.resolve_legacy_step(dev)["key_env"] == "DEV_GEMINI_API_KEY"


def test_a_key_hint_from_the_wrong_pool_is_replaced():
    stored = {"provider": "gemini", "model": "gemini-3.1-flash-lite", "key_env": "PROD_GROQ_120B_KEY_1"}
    assert mc.resolve_legacy_step(stored)["key_env"] == "PROD_GEMINI_KEY_1"
    twenty = {"provider": "groq", "model": "openai/gpt-oss-20b", "key_env": "PROD_GROQ_120B_KEY_1"}
    assert mc.resolve_legacy_step(twenty)["key_env"] == "PROD_GROQ_20B_KEY_1"


def test_a_catalog_step_with_no_key_env_gets_one():
    stored = {"provider": "anthropic", "model": "claude-haiku-5-5"}
    assert mc.resolve_legacy_step(stored)["key_env"] == "PROD_ANTHROPIC_KEY_1"


def test_a_model_id_under_the_wrong_provider_is_not_in_the_catalog():
    stored = {"provider": "gemini", "model": "openai/gpt-oss-120b", "key_env": "x"}
    assert mc.resolve_legacy_step(stored) == mc.slot_chain("work")[0]


@pytest.mark.parametrize("garbage", [None, {}, "text", 5, [], {"provider": "groq"}, {"model": "x"}])
def test_a_malformed_step_never_raises(garbage):
    assert mc.resolve_legacy_step(garbage, slot="fast") == mc.slot_chain("fast")[0]


# ---------------------------------------------------------------------------
# Reasoning effort tables (data only; PV-08 uses them)
# ---------------------------------------------------------------------------

def test_effort_table_is_complete_and_matches_the_guide():
    assert tuple(mc.EFFORT_TABLE) == mc.RUN_MODES == ("fast", "simple", "auto", "expert", "beast")
    assert mc.EFFORT_TABLE == {
        "fast":   {"light": "min",    "standard": "min",    "heavy": "low"},
        "simple": {"light": "min",    "standard": "low",    "heavy": "low"},
        "auto":   {"light": "low",    "standard": "low",    "heavy": "medium"},
        "expert": {"light": "low",    "standard": "medium", "heavy": "high"},
        "beast":  {"light": "medium", "standard": "high",   "heavy": "high"},
    }
    for mode in mc.RUN_MODES:
        assert set(mc.EFFORT_TABLE[mode]) == set(mc.EFFORT_CLASSES)
        assert set(mc.EFFORT_TABLE[mode].values()) <= set(mc.EFFORT_LEVELS)


def test_effort_never_decreases_as_the_mode_gets_stronger():
    rank = {level: i for i, level in enumerate(mc.EFFORT_LEVELS)}
    for cls in mc.EFFORT_CLASSES:
        ranks = [rank[mc.effort_level(mode, cls)] for mode in mc.RUN_MODES]
        assert ranks == sorted(ranks), cls
    for mode in mc.RUN_MODES:  # and never decreases from light to heavy within a mode
        ranks = [rank[mc.effort_level(mode, cls)] for cls in mc.EFFORT_CLASSES]
        assert ranks == sorted(ranks), mode


@pytest.mark.parametrize("mode", mc.RUN_MODES)
@pytest.mark.parametrize("cls", mc.EFFORT_CLASSES)
def test_effort_level_reads_the_table(mode, cls):
    assert mc.effort_level(mode, cls) == mc.EFFORT_TABLE[mode][cls]


def test_effort_level_tolerates_case_whitespace_and_missing_mode():
    assert mc.effort_level(" BEAST ", "heavy") == "high"
    assert mc.effort_level(None, "heavy") == mc.EFFORT_TABLE["auto"]["heavy"]
    assert mc.effort_level("", "light") == mc.EFFORT_TABLE["auto"]["light"]


def test_effort_level_unknown_mode_or_class_never_raises(caplog):
    with caplog.at_level(logging.WARNING, logger="eo.model_catalog"):
        assert mc.effort_level("turbo", "heavy") == mc.EFFORT_TABLE["auto"]["heavy"]
        assert mc.effort_level("turbo", "heavy") == mc.EFFORT_TABLE["auto"]["heavy"]
    assert len(caplog.records) == 1  # one warning for the unknown mode
    assert mc.effort_level("beast", "weird") == mc.EFFORT_TABLE["beast"]["standard"]


@pytest.mark.parametrize("model_key, expected", [
    ("gpt-oss-120b", {"min": "low", "low": "low", "medium": "medium", "high": "high"}),
    ("gpt-oss-20b", {"min": "low", "low": "low", "medium": "medium", "high": "high"}),
    ("haiku-5-5", {"min": "low", "low": "low", "medium": "medium", "high": "high"}),
    ("gemini-3-1-flash-lite", {"min": "minimal", "low": "low", "medium": "medium", "high": "high"}),
])
def test_effort_value_maps_each_level_to_the_providers_own_parameter(model_key, expected):
    assert {level: mc.effort_value(level, model_key) for level in mc.EFFORT_LEVELS} == expected


def test_groq_never_gets_an_effort_value_it_rejects():
    # Groq's gpt-oss accepts only low / medium / high: no "none", no "minimal"
    for level in mc.EFFORT_LEVELS:
        assert mc.effort_value(level, "gpt-oss-120b") in {"low", "medium", "high"}


def test_effort_value_rejects_typos():
    with pytest.raises(KeyError):
        mc.effort_value("extreme", "gpt-oss-120b")
    with pytest.raises(KeyError):
        mc.effort_value("low", "gpt-oss-1200b")


# ---------------------------------------------------------------------------
# Drift guards against the code the catalog was copied from
# ---------------------------------------------------------------------------

def test_gemini_base_url_equals_the_one_llm_client_uses():
    from utils import llm_client
    assert mc.PROVIDERS["gemini"]["base_url"] == llm_client.GEMINI_BASE_URL


def test_groq_base_url_equals_the_groq_sdks_default():
    # _get_groq() sets no base_url, so the groq SDK's own default is the truth
    groq = pytest.importorskip("groq")
    default = str(groq.Groq(api_key="not-a-real-key").base_url)
    assert mc.PROVIDERS["groq"]["base_url"].rstrip("/") == default.rstrip("/")


# ---------------------------------------------------------------------------
# Static guarantees about the module and the codebase
# ---------------------------------------------------------------------------

_KEY_SHAPES = re.compile(
    r"(gsk_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{30,}|sk-ant-[A-Za-z0-9_-]{20,}|sk-or-[A-Za-z0-9_-]{20,}"
    r"|hf_[A-Za-z0-9]{25,}|tvly-[A-Za-z0-9_-]{15,}|pplx-[A-Za-z0-9]{20,})"
)


def test_the_catalog_contains_no_key_value():
    assert _KEY_SHAPES.search(CATALOG_SOURCE) is None
    assert not re.search(r"^\s*(PROD|DEV)_[A-Z0-9_]+\s*=\s*[\"'][^\"']+[\"']", CATALOG_SOURCE, re.M)


def test_the_catalog_imports_only_the_standard_library():
    allowed = {"__future__", "logging", "os", "re"}
    imported = set()
    for node in ast.walk(ast.parse(CATALOG_SOURCE)):
        if isinstance(node, ast.Import):
            imported |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
    # in particular: never llm_client, registry or dynamic_chain (import cycle)
    assert imported <= allowed, imported - allowed


def _reads_production_key_by_literal(tree) -> list:
    """Line numbers where code reads a PROD_* variable by a literal name via
    os.getenv(...), os.environ.get(...) or os.environ[...]."""
    def is_environ(node):
        return isinstance(node, ast.Attribute) and node.attr == "environ"

    def literal(node):
        return (isinstance(node, ast.Constant) and isinstance(node.value, str)
                and node.value.startswith("PROD_"))

    hits = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and node.args and literal(node.args[0]):
            func = node.func
            if isinstance(func, ast.Attribute) and (
                    func.attr == "getenv" or (func.attr == "get" and is_environ(func.value))):
                hits.append(node.lineno)
        elif isinstance(node, ast.Subscript) and is_environ(node.value) and literal(node.slice):
            hits.append(node.lineno)
    return hits


def test_no_module_reads_a_production_key_by_literal_name():
    """Guide rule 9: every read of a production key goes through the catalog
    (pool_keys / api_key). This module builds names from the pool prefixes, so
    it contains no such literal either."""
    offenders = []
    for path in sorted(BACKEND.rglob("*.py")):
        rel = path.relative_to(BACKEND)
        if rel.parts[0] == "tests" or {"node_modules", "venv", ".venv", "data", "__pycache__"} & set(rel.parts):
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        offenders += [f"{rel.as_posix()}:{line}" for line in _reads_production_key_by_literal(tree)]
    assert offenders == []


def test_the_literal_read_detector_actually_detects():
    for code in ('import os\nos.getenv("PROD_GROQ_120B_KEY_1")',
                 'import os\nos.environ.get("PROD_GEMINI_KEY_1")',
                 'import os\nx = os.environ["PROD_ANTHROPIC_KEY_1"]'):
        assert _reads_production_key_by_literal(ast.parse(code)) == [2], code
    assert _reads_production_key_by_literal(ast.parse('import os\nos.getenv("HOME")')) == []


# ---------------------------------------------------------------------------
# PV-09: what the registry view needs from the catalog
# ---------------------------------------------------------------------------

def test_every_pool_has_non_empty_strengths():
    """The registry copies `strengths` from the pool into every account entry
    (PV-09). A pool without them would give its accounts an empty list."""
    for name, pool in mc.POOLS.items():
        assert isinstance(pool["strengths"], list) and pool["strengths"], name
        assert all(isinstance(s, str) and s.strip() for s in pool["strengths"]), name
        assert len(pool["strengths"]) == len(set(pool["strengths"])), name


def test_the_strengths_are_marked_unverified_in_the_source():
    """Guide PV-09: anything not measured is marked UNVERIFIED. Nothing here
    was measured on these four models, so the marker must stay until PV-19."""
    assert "strengths" in CATALOG_SOURCE
    assert "UNVERIFIED" in CATALOG_SOURCE[CATALOG_SOURCE.index("POOLS = {"):CATALOG_SOURCE.index("PERPLEXITY_KEY_ENV")]


def test_pool_key_names_lists_configured_keys_in_number_order(monkeypatch):
    monkeypatch.setenv("PROD_GEMINI_KEY_10", "x")
    monkeypatch.setenv("PROD_GEMINI_KEY_2", "x")
    assert mc.pool_key_names("gemini") == ["PROD_GEMINI_KEY_2", "PROD_GEMINI_KEY_10"]


def test_pool_key_names_falls_back_to_the_placeholder_when_nothing_is_set():
    for pool in mc.POOLS:
        assert mc.pool_key_names(pool) == [mc.primary_key(pool)]
        assert mc.pool_key_names(pool) == [mc.POOLS[pool]["key_prefix"] + "1"]


def test_pool_key_names_uses_the_dev_key_in_dev_mode(monkeypatch):
    monkeypatch.setenv("MINIME_USE_DEV_KEYS", "1")
    monkeypatch.setenv("DEV_GEMINI_API_KEY", "x")
    assert mc.pool_key_names("gemini") == ["DEV_GEMINI_API_KEY"]
    assert mc.pool_key_names("anthropic") == ["PROD_ANTHROPIC_KEY_1"]  # no dev key: placeholder


def test_pool_key_names_raises_on_an_unknown_pool():
    with pytest.raises(KeyError):
        mc.pool_key_names("openrouter")


@pytest.mark.parametrize("slot", sorted(mc.SLOTS))
def test_pool_order_follows_the_slot_then_the_tail_with_each_pool_once(slot):
    order = mc.pool_order(slot)
    assert len(order) == len(set(order))
    assert set(order) == set(mc.POOLS)
    first_models = [mc.MODELS[key]["pool"] for key in mc.SLOTS[slot] + mc.tail_models(slot)]
    assert order == list(dict.fromkeys(first_models))


def test_pool_order_examples():
    assert mc.pool_order("fast")[0] == "groq-20b"
    assert mc.pool_order("work")[0] == "groq-120b"
    assert mc.pool_order("code")[0] == "anthropic"
    assert mc.pool_order("long")[0] == "gemini"


def test_pool_order_raises_on_an_unknown_slot():
    with pytest.raises(KeyError):
        mc.pool_order("nope")


# ---------------------------------------------------------------------------
# step_key_hint (PV-10): the key a chain step asks for, also when its hint was cleared
# ---------------------------------------------------------------------------

def test_step_key_hint_returns_the_steps_own_hint():
    assert mc.step_key_hint({"provider": "groq", "model": "openai/gpt-oss-120b",
                             "pool": "groq-120b", "key_env": "PROD_GROQ_120B_KEY_2"}) == "PROD_GROQ_120B_KEY_2"


def test_step_key_hint_falls_back_to_the_primary_key_of_the_steps_pool():
    assert mc.step_key_hint({"provider": "groq", "model": "openai/gpt-oss-20b", "pool": "groq-20b"}) == "PROD_GROQ_20B_KEY_1"
    assert mc.step_key_hint({"pool": "anthropic", "key_env": None}) == "PROD_ANTHROPIC_KEY_1"
    assert mc.step_key_hint({"pool": "gemini", "key_env": ""}) == "PROD_GEMINI_KEY_1"


def test_step_key_hint_finds_the_pool_from_provider_and_model_when_the_step_has_none():
    assert mc.step_key_hint({"provider": "groq", "model": "openai/gpt-oss-20b"}) == "PROD_GROQ_20B_KEY_1"
    assert mc.step_key_hint({"provider": "gemini", "model": "gemini-3.1-flash-lite"}) == "PROD_GEMINI_KEY_1"
    # a pool name the catalog does not have is ignored in favour of provider + model
    assert mc.step_key_hint({"pool": "nope", "provider": "anthropic", "model": "claude-haiku-5-5"}) == "PROD_ANTHROPIC_KEY_1"


def test_step_key_hint_follows_the_dev_keys(monkeypatch):
    monkeypatch.setenv("MINIME_USE_DEV_KEYS", "1")
    monkeypatch.setenv("DEV_GROQ_API_KEY", "x")
    assert mc.step_key_hint({"pool": "groq-20b"}) == "DEV_GROQ_API_KEY"


@pytest.mark.parametrize("step", [
    None, "PROD_GROQ_120B_KEY_1", 7, [], {}, {"provider": "mistral", "model": "mistral-medium-latest"},
    {"pool": ["groq-120b"]}, {"provider": ["groq"], "model": {"a": 1}},
])
def test_step_key_hint_is_none_for_a_step_that_names_no_catalog_pool_and_never_raises(step):
    assert mc.step_key_hint(step) is None
