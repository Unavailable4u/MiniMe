"""
tests/unit/test_pv11d_chains.py -- PV-11d of the provider consolidation (hardware).

The hardware files used to name accounts and models themselves (a Groq pair in
three places, an OpenRouter step in the part price finder and in the three
mech pools). Each now takes its role's chain from the catalog. This file covers
the role map, which chain each call site hands to generate_text(), and that the
static chains and the OpenRouter safety-verdict retry are gone. No test calls a
provider.
"""
import pytest

import agents.hardware_speccer as hs
import agents.mech_primitive_pool as mech_primitive_pool
import agents.mech_section_pool as mech_section_pool
import agents.mech_subsection_pool as mech_subsection_pool
import agents.part_price_finder as ppf
from eo import mech_mass, mech_motion, mech_thermal
from eo import model_catalog as mc
from eo.dynamic_chain import build_fallback_chain, build_fallback_chain_preferring

FAST_ROLES = (
    "part_price_finder", "mech_mass", "mech_motion", "mech_thermal",
    "mech_primitive", "mech_section", "mech_subsection",
)


def _models(chain):
    return [step["model"] for step in chain]


def _slot_order(slot):
    return [mc.MODELS[key]["id"] for key in mc.SLOTS[slot]]


# ---------------------------------------------------------------------------
# The role map
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("role", FAST_ROLES)
def test_each_short_answer_role_is_on_the_fast_slot(role):
    assert mc.ROLE_TO_SLOT[role] == "fast"
    assert mc.slot_for_role(role) == "fast"
    assert _models(build_fallback_chain(role))[:len(mc.SLOTS["fast"])] == _slot_order("fast")


def test_the_hardware_speccer_is_on_the_work_slot():
    """Its parts list and wiring are large strict-JSON answers; it is the sibling of the diagrammers."""
    assert mc.ROLE_TO_SLOT["hardware_speccer"] == "work"
    assert _models(build_fallback_chain("hardware_speccer"))[:len(mc.SLOTS["work"])] == _slot_order("work")


@pytest.mark.parametrize("role", FAST_ROLES + ("hardware_speccer",))
def test_every_chain_ends_with_the_whole_catalog(role):
    """The tail rule (PD-11): no role depends on one model, whatever its slot lists."""
    assert set(_models(build_fallback_chain(role))) == {spec["id"] for spec in mc.MODELS.values()}


# ---------------------------------------------------------------------------
# No static chain is left behind
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("module", [
    ppf, hs, mech_mass, mech_motion, mech_thermal,
], ids=lambda m: m.__name__)
def test_the_static_fallback_chain_is_gone(module):
    assert not hasattr(module, "FALLBACK_CHAIN")


def test_the_openrouter_safety_verdict_machinery_is_gone():
    assert not hasattr(ppf, "_is_openrouter_safety_verdict")
    assert not hasattr(ppf, "_OPENROUTER_SAFETY_VERDICT_PATTERN")


# ---------------------------------------------------------------------------
# agents/part_price_finder.py
# ---------------------------------------------------------------------------

BD_SNIPPETS = [{"url": "https://startech.com.bd/esp32", "snippet": "ESP32 DevKit price 1,200 BDT"}]
LISTING_REPLY = '{"found": true, "listings": [{"vendor": "Startech", "product_name": "ESP32", "price_bdt": 1200, "url": "https://x"}]}'


@pytest.fixture
def price_env(monkeypatch):
    """Search returns a snippet for every domain, the cache never answers or stores, and the
    injection filter lets the snippets through unchanged."""
    monkeypatch.setattr(ppf, "web_search", lambda query, domains=None, agent_name=None: list(BD_SNIPPETS))
    monkeypatch.setattr(ppf, "get_cached_price", lambda *a, **k: None)
    monkeypatch.setattr(ppf, "set_cached_price", lambda *a, **k: None)
    monkeypatch.setattr(ppf, "filter_snippets", lambda snippets: snippets)


def test_find_price_uses_the_role_chain_when_no_chain_is_given(price_env, mock_llm):
    mock_llm.set_response(LISTING_REPLY)
    result = ppf.find_price("ESP32 DevKit", force_refresh=True)
    assert result["listings"][0]["price_bdt"] == 1200
    assert mock_llm.mock.call_args.kwargs["chain"] == build_fallback_chain("part_price_finder")


def test_find_price_uses_the_callers_chain_exactly(price_env, mock_llm):
    mock_llm.set_response(LISTING_REPLY)
    chain = build_fallback_chain_preferring("part_price_finder", "PROD_GEMINI_KEY_2")
    ppf.find_price("ESP32 DevKit", force_refresh=True, chain_override=chain)
    assert mock_llm.mock.call_args.kwargs["chain"] is chain


def test_the_international_fallback_uses_the_role_chain_too(monkeypatch, price_env, mock_llm):
    def _search(query, domains=None, agent_name=None):
        return list(BD_SNIPPETS) if domains and domains[0] in ppf.INTL_VENDOR_DOMAINS else []

    monkeypatch.setattr(ppf, "web_search", _search)
    mock_llm.set_response(LISTING_REPLY)
    ppf.find_price("ESP32 DevKit", force_refresh=True)
    assert mock_llm.mock.call_count == 1
    assert mock_llm.mock.call_args.kwargs["chain"] == build_fallback_chain("part_price_finder")


def test_a_safety_verdict_reply_is_one_call_and_an_empty_result(price_env, mock_llm):
    """The retry that dropped the "openrouter/free" step is gone: with no such step in any chain
    it would only have asked the same chain a second time."""
    mock_llm.set_response("User Safety: safe")
    result = ppf.find_price("ESP32 DevKit", force_refresh=True)
    assert mock_llm.mock.call_count == 1
    assert result["listings"] == []


def test_the_agent_name_label_is_unchanged(price_env, mock_llm):
    mock_llm.set_response(LISTING_REPLY)
    ppf.find_price("ESP32 DevKit", force_refresh=True, agent_name="part_price_finder_3")
    assert mock_llm.mock.call_args.kwargs["agent_name"] == "part_price_finder_3"


# ---------------------------------------------------------------------------
# agents/hardware_speccer.py
# ---------------------------------------------------------------------------

class _Stop(Exception):
    pass


def test_run_hardware_speccer_asks_for_its_own_role(monkeypatch):
    asked = []

    def _spy(role, *args, **kwargs):
        asked.append(role)
        raise _Stop

    monkeypatch.setattr("eo.dynamic_chain.build_fallback_chain", _spy)
    monkeypatch.setattr(hs, "_read_prd_context", lambda session_id: "a PRD")
    with pytest.raises(_Stop):
        hs.run_hardware_speccer(session_id="s1", workspace_id="ws1")
    assert asked == ["hardware_speccer"]


def _price_with_workers(monkeypatch, key_envs):
    """_populate_prices() with the given worker keys; returns the chain_override of every find_price()."""
    chains = []

    def _fake_find_price(name, chain_override=None, agent_name=None, **kwargs):
        chains.append(chain_override)
        return {"listings": [{"price_bdt": 100, "vendor": "V", "url": "https://v"}], "checked_at": "2026-01-01T00:00:00Z"}

    monkeypatch.setattr("agents.part_price_finder.find_price", _fake_find_price)
    monkeypatch.setattr("eo.worker_pool._select_workers", lambda *a, **k: list(key_envs))
    parts = [{"id": "mcu_1", "name": "ESP32", "category": "mcu", "qty": 1}]
    hs._populate_prices(parts, session_id="s1")
    return chains


def test_a_price_worker_gets_the_role_chain_with_its_key_first(monkeypatch):
    (chain,) = _price_with_workers(monkeypatch, ["PROD_GEMINI_KEY_2"])
    assert chain[0]["pool"] == "gemini" and chain[0]["key_env"] == "PROD_GEMINI_KEY_2"
    # the same steps as the role's chain: one is moved to the front, none is added or repeated
    assert sorted(_models(chain)) == sorted(_models(build_fallback_chain("part_price_finder")))
    assert len(chain) == len(set(_models(chain)))


def test_a_price_worker_chain_starts_on_the_slot_model_for_the_slots_own_key(monkeypatch):
    (chain,) = _price_with_workers(monkeypatch, ["PROD_GROQ_20B_KEY_1"])
    assert chain[0]["pool"] == "groq-20b"
    assert _models(chain)[:len(mc.SLOTS["fast"])] == _slot_order("fast")


def test_without_tagged_accounts_find_price_gets_no_chain_and_uses_the_role_chain(monkeypatch):
    def _no_workers(*args, **kwargs):
        raise RuntimeError("no accounts tagged for this role in this test")

    chains = []

    def _fake_find_price(name, chain_override=None, **kwargs):
        chains.append(chain_override)
        return {"listings": [], "checked_at": "2026-01-01T00:00:00Z"}

    monkeypatch.setattr("agents.part_price_finder.find_price", _fake_find_price)
    monkeypatch.setattr("eo.worker_pool._select_workers", _no_workers)
    hs._populate_prices([{"id": "r1", "name": "10k resistor", "category": "passive", "qty": 1}], session_id="s1")
    assert chains == [None]


# ---------------------------------------------------------------------------
# eo/mech_mass.py, eo/mech_motion.py, eo/mech_thermal.py
# ---------------------------------------------------------------------------

ESTIMATORS = [
    ("mech_mass", mech_mass.estimate_mass, '{"mass_g": 12.5}'),
    ("mech_motion", mech_motion.estimate_motion, "NONE"),
    ("mech_thermal", mech_thermal.estimate_thermal_and_vibration, '{"thermal_class": "none", "vibration_source": false}'),
]


@pytest.mark.parametrize("role,call,reply", ESTIMATORS, ids=[e[0] for e in ESTIMATORS])
def test_each_estimator_asks_for_its_own_role_chain(role, call, reply, mock_llm):
    mock_llm.set_response(reply)
    call({"name": "SG90 servo", "generic_name": "servo_motor", "description": "micro servo"})
    assert mock_llm.mock.call_count == 1
    assert mock_llm.mock.call_args.args[2] == build_fallback_chain(role)


def test_the_estimators_agent_names_are_unchanged(mock_llm):
    names = []
    for _role, call, reply in ESTIMATORS:
        mock_llm.set_response(reply)
        call({"name": "SG90 servo", "generic_name": "servo_motor"})
        names.append(mock_llm.mock.call_args.kwargs["agent_name"])
    assert names == ["Mech Mass Estimator", "Mech Motion Estimator", "Mech Thermal/Vibration Estimator"]


# ---------------------------------------------------------------------------
# The three mech pools: the worker's key is a preference, the chain is the role's
# ---------------------------------------------------------------------------

PART = {"id": "mcu_1", "name": "ESP32", "generic_name": "esp32", "category": "mcu", "description": "board"}
PLACEMENT = {"part_id": "mcu_1", "x": 0, "y": 0, "z": 0, "w": 20, "h": 10, "d": 20}


def _pool_calls():
    return [
        ("mech_primitive", mech_primitive_pool.ROLE_TAG,
         lambda key: mech_primitive_pool._generate_primitives(PLACEMENT, PART, key, "mech_primitive_1")),
        ("mech_section", mech_section_pool.ROLE_TAG,
         lambda key: mech_section_pool._generate_section_offsets(
             "sec_1", "mcu_1", ["s_1"], {"mcu_1": {"w": 20, "h": 10, "d": 20}, "s_1": {"w": 5, "h": 5, "d": 5}},
             key, "mech_section_1")),
        ("mech_subsection", mech_subsection_pool.ROLE_TAG,
         lambda key: mech_subsection_pool._generate_relative_placement(
             {"part_id": "s_1", "w": 5, "h": 5, "d": 5}, {"part_id": "mcu_1", "w": 20, "h": 10, "d": 20},
             "sub_1", "mcu_1", key, "mech_subsection_1")),
    ]


@pytest.mark.parametrize("index", [0, 1, 2], ids=["primitive", "section", "subsection"])
def test_a_pool_worker_gets_the_role_chain_with_its_key_first(index, mock_llm):
    role, role_tag, call = _pool_calls()[index]
    assert role_tag == role
    mock_llm.set_response("{}")
    call("PROD_GEMINI_KEY_2")
    chain = mock_llm.mock.call_args.args[2]
    assert chain[0]["pool"] == "gemini" and chain[0]["key_env"] == "PROD_GEMINI_KEY_2"
    assert sorted(_models(chain)) == sorted(_models(build_fallback_chain(role)))
    assert all(step["provider"] != "openrouter" for step in chain)


@pytest.mark.parametrize("index", [0, 1, 2], ids=["primitive", "section", "subsection"])
def test_a_pool_worker_without_a_key_gets_the_plain_role_chain(index, mock_llm):
    role, _role_tag, call = _pool_calls()[index]
    mock_llm.set_response("{}")
    call(None)
    assert mock_llm.mock.call_args.args[2] == build_fallback_chain(role)


@pytest.mark.parametrize("index", [0, 1, 2], ids=["primitive", "section", "subsection"])
def test_a_pool_worker_given_a_retired_key_name_still_runs(index, mock_llm):
    """A Panel plan or a resumed run can still hand a retired name (PD-11: it is only a hint)."""
    role, _role_tag, call = _pool_calls()[index]
    mock_llm.set_response("{}")
    call("OPENROUTER_API_KEY_3")
    chain = mock_llm.mock.call_args.args[2]
    assert sorted(_models(chain)) == sorted(_models(build_fallback_chain(role)))
