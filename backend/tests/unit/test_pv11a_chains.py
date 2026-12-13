"""
tests/unit/test_pv11a_chains.py -- PV-11a of the provider consolidation (intake
and routing).

The nine files of the batch used to carry hardcoded chains on dedicated or
reserved accounts. Each now asks the catalog for its role's chain when it needs
one. Files whose own test file already pins the chain (responder, idea_planner,
prompt_writer_lean, fact_summarizer) are covered there; this file covers the
rest and the role map: sga, inspector, panel, output_organizer, prompt_writer.
No test calls a provider.
"""
import pytest

from eo import inspector, model_catalog as mc, panel, sga
from eo.dynamic_chain import build_fallback_chain
from memory.bus import KEYS, write

ALL_MODEL_IDS = sorted(spec["id"] for spec in mc.MODELS.values())

BATCH_A_ROLES = {
    "sga": "fast", "inspector": "fast", "responder": "fast", "prompt_writer": "fast",
    "prompt_writer_lean": "fast", "output_organizer": "fast", "fact_summarizer": "fast",
    "idea_planner": "work",
    "panel_member_b": "work", "panel_member_c": "work", "panel_brief_writer": "work",
}


def _assert_full_chain(chain, first_model):
    assert chain[0]["model"] == first_model
    assert sorted(step["model"] for step in chain) == ALL_MODEL_IDS
    assert all(step["key_env"].startswith("PROD_") for step in chain)


@pytest.mark.parametrize("role,slot", sorted(BATCH_A_ROLES.items()))
def test_each_role_of_the_batch_has_its_slot(role, slot):
    assert mc.ROLE_TO_SLOT[role] == slot
    assert mc.slot_for_role(role) == slot


# ---------------------------------------------------------------------------
# eo/sga.py
# ---------------------------------------------------------------------------

def test_sga_chains_is_built_per_lookup_for_the_three_agents():
    assert list(sga.SGA_CHAINS) == ["sga_1", "sga_2", "sga_3"]
    assert len(sga.SGA_CHAINS) == 3
    for agent_key in sga.SGA_CHAINS:
        chain = sga.SGA_CHAINS[agent_key]
        _assert_full_chain(chain, "openai/gpt-oss-20b")
        assert [step["max_tokens"] for step in chain] == [1024] * len(chain)
        assert chain == [{**step, "max_tokens": 1024} for step in build_fallback_chain("sga")]


def test_an_sga_chain_is_a_fresh_copy_each_time():
    first = sga.SGA_CHAINS["sga_1"]
    first[0]["key_env"] = "EDITED"
    first.append({"provider": "x"})
    again = sga.SGA_CHAINS["sga_1"]
    assert again[0]["key_env"] == "PROD_GROQ_20B_KEY_1"
    assert len(again) == len(mc.MODELS)


@pytest.mark.parametrize("bad", ["sga_0", "sga_4", "", None, "SGA_GROQ_1"])
def test_an_unknown_sga_agent_is_a_key_error(bad):
    with pytest.raises(KeyError):
        sga.SGA_CHAINS[bad]


def test_conversation_memory_can_still_read_sga_chains():
    from eo.sga import SGA_CHAINS  # the lazy import conversation_memory.py makes
    assert SGA_CHAINS["sga_1"][0]["model"] == "openai/gpt-oss-20b"


def test_an_sga_call_hands_its_chain_to_generate_text(mock_llm):
    mock_llm.set_json_response({"answer": "hi", "memorable": False, "category": None})
    sga._call_one("sga_2", "say hi")
    assert mock_llm.mock.call_args.kwargs["chain"] == sga.SGA_CHAINS["sga_2"]


# ---------------------------------------------------------------------------
# eo/inspector.py
# ---------------------------------------------------------------------------

def test_the_inspector_chain_is_the_fast_chain_with_its_token_budget():
    chain = inspector._chain()
    _assert_full_chain(chain, "openai/gpt-oss-20b")
    assert [step["max_tokens"] for step in chain] == [3000] * len(chain)
    assert chain == [{**step, "max_tokens": 3000} for step in build_fallback_chain("inspector")]
    assert not hasattr(inspector, "CHAIN")


def test_classify_hands_the_inspector_chain_to_generate_text(mock_llm):
    mock_llm.set_json_response({
        "path": "instant", "directed_task_type": None, "confidence": 0.9, "domain": "general",
        "reasoning": "trivial", "suggested_agents": ["responder"], "execution_order": ["responder"],
        "parallel_groups": [],
    })
    inspector.classify("what is 2+2?")
    assert mock_llm.mock.call_args.kwargs["chain"] == inspector._chain()


# ---------------------------------------------------------------------------
# eo/panel.py
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("builder,role", [
    (panel._member_b_chain, "panel_member_b"),
    (panel._member_c_chain, "panel_member_c"),
    (panel._brief_writer_chain, "panel_brief_writer"),
])
def test_each_panel_chain_is_the_work_chain_of_its_role(builder, role):
    chain = builder()
    _assert_full_chain(chain, "openai/gpt-oss-120b")
    assert chain == build_fallback_chain(role)


def test_the_panel_has_no_module_level_chains_or_retired_providers():
    for name in ("MEMBER_B_CHAIN", "MEMBER_C_CHAIN", "BRIEF_WRITER_CHAIN"):
        assert not hasattr(panel, name), name
    providers = {step["provider"] for build in (panel._member_b_chain, panel._member_c_chain,
                                                  panel._brief_writer_chain) for step in build()}
    assert providers == {"groq", "gemini", "anthropic"}


@pytest.fixture
def role_spy(monkeypatch):
    """All three Panel roles map to the same slot, so their real chains are equal;
    to see WHICH role each call site asks for, make the builder answer with the role."""
    import eo.dynamic_chain as dynamic_chain
    monkeypatch.setattr(dynamic_chain, "build_fallback_chain", lambda role, *a, **k: [{"role": role}])


def test_run_panel_gives_member_b_and_member_c_their_own_chains(monkeypatch, role_spy):
    seen = {}

    def fake_vote(label, task_text, chain):
        seen[label] = chain
        return dict(panel._UNREACHABLE_VOTE)

    monkeypatch.setattr(panel, "_get_member_vote", fake_vote)
    panel.run_panel("do something", dict(panel._UNREACHABLE_VOTE))
    assert seen == {"B": [{"role": "panel_member_b"}], "C": [{"role": "panel_member_c"}]}


def test_writing_a_new_role_brief_uses_the_brief_writer_chain(mock_llm, fake_bus, monkeypatch, role_spy):
    monkeypatch.setattr(panel, "get_role_prompt", lambda role_name, *a, **k: None)
    mock_llm.set_response("Do the thing well and say so plainly.")
    panel._get_or_write_role_prompt("a_brand_new_role", "some task")
    assert mock_llm.mock.call_args.kwargs["chain"] == [{"role": "panel_brief_writer"}]


# ---------------------------------------------------------------------------
# agents/output_organizer.py and agents/prompt_writer.py
# ---------------------------------------------------------------------------

def test_output_organizer_uses_the_fast_chain_and_has_no_static_fallback(mock_llm):
    from agents import output_organizer

    mock_llm.set_response("Merged.\n---DEDUP_NOTES---\n{}")
    output_organizer.organize_final_answer(
        {"writer": {"text": "one"}, "editor": {"text": "two"}}, user_request="merge these")
    chain = mock_llm.mock.call_args.kwargs["chain"]
    _assert_full_chain(chain, "openai/gpt-oss-20b")
    assert chain == build_fallback_chain("output_organizer")
    assert not hasattr(output_organizer, "FALLBACK_CHAIN")


def test_prompt_writer_uses_the_fast_chain_and_has_no_static_fallback(mock_llm, fake_bus):
    from agents import prompt_writer

    write(KEYS["current_plan"], {"cycle_goal": "build a thing"})
    mock_llm.set_json_response({"modules": [{"name": "m", "description": "d", "inputs": "i",
                                              "outputs": "o", "edge_cases": []}]})
    prompt_writer.run()
    chain = mock_llm.mock.call_args.args[2] if len(mock_llm.mock.call_args.args) > 2 \
        else mock_llm.mock.call_args.kwargs["chain"]
    _assert_full_chain(chain, "openai/gpt-oss-20b")
    assert chain == build_fallback_chain("prompt_writer")
    assert not hasattr(prompt_writer, "FALLBACK_CHAIN")


# ---------------------------------------------------------------------------
# The Panel is `heavy` (guide 4.5: "plan quality decides the whole run")
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("role", ["panel_member_b", "panel_member_c", "panel_brief_writer"])
def test_every_panel_role_runs_heavy_although_its_slot_is_work(role):
    assert mc.slot_for_role(role) == "work"
    assert mc.ROLE_EFFORT_CLASS[role] == "heavy"
    assert {step["effort_class"] for step in build_fallback_chain(role)} == {"heavy"}


def test_the_other_roles_of_the_batch_keep_the_class_of_their_slot():
    for role, slot in BATCH_A_ROLES.items():
        if not role.startswith("panel_"):
            assert role not in mc.ROLE_EFFORT_CLASS
            expected = mc.effort_class(slot)
            assert {step["effort_class"] for step in build_fallback_chain(role)} == {expected}
