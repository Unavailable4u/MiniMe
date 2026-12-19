"""
tests/unit/test_pv11e_chains.py -- PV-11e of the provider consolidation (memory, graph, skills, diagrams).

The two diagrammers kept a static Groq pair behind `or FALLBACK_CHAIN`, and the skill library
condensed its research with its own Groq / OpenRouter list (`CONDENSE_CHAIN`). Each now takes its
role's chain from the catalog; the knowledge graph no longer records embedding usage. This file covers
the role map, which chain each call site hands to generate_text(), and that the static chains are
gone. No test calls a provider.
"""
from unittest.mock import MagicMock

import pytest

from agents import architecture_diagrammer, schema_diagrammer
from eo import knowledge_graph, skill_library
from eo import model_catalog as mc
from eo.dynamic_chain import build_fallback_chain
from memory.bus import write

WORK_ROLES = ("architecture_diagrammer", "schema_diagrammer", "skill_library")


def _models(chain):
    return [step["model"] for step in chain]


def _slot_order(slot):
    return [mc.MODELS[key]["id"] for key in mc.SLOTS[slot]]


# ---------------------------------------------------------------------------
# The role map
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("role", WORK_ROLES)
def test_each_role_of_the_batch_is_on_the_work_slot(role):
    assert mc.ROLE_TO_SLOT[role] == "work"
    assert mc.slot_for_role(role) == "work"
    assert _models(build_fallback_chain(role))[:len(mc.SLOTS["work"])] == _slot_order("work")


@pytest.mark.parametrize("role", WORK_ROLES)
def test_every_chain_ends_with_the_whole_catalog(role):
    """The tail rule (PD-11): the diagrammers once crashed on a one-entry chain; none depends on one model now."""
    assert set(_models(build_fallback_chain(role))) == {spec["id"] for spec in mc.MODELS.values()}


# ---------------------------------------------------------------------------
# No static chain is left behind
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("module", [architecture_diagrammer, schema_diagrammer], ids=lambda m: m.__name__)
def test_the_diagrammers_have_no_static_fallback_chain(module):
    assert not hasattr(module, "FALLBACK_CHAIN")


def test_the_skill_library_has_no_condense_chain():
    assert not hasattr(skill_library, "CONDENSE_CHAIN")


def test_the_knowledge_graph_no_longer_records_embedding_usage():
    assert not hasattr(knowledge_graph, "log_usage")


# ---------------------------------------------------------------------------
# The diagrammers
# ---------------------------------------------------------------------------

DIAGRAMMERS = [
    (architecture_diagrammer, architecture_diagrammer.run_architecture_diagrammer, "architecture_diagrammer",
     "Architecture Diagrammer", {"diagram_type": "component", "components": [], "edges": []}),
    (schema_diagrammer, schema_diagrammer.run_schema_diagrammer, "schema_diagrammer",
     "Schema Diagrammer", {"entities": [], "relationships": []}),
]


def _seed_prd(session_id):
    write(f"stage_output:{session_id}:prd_writer", "A PRD describing user accounts and an API.")


@pytest.mark.parametrize("module,run,role,label,reply", DIAGRAMMERS, ids=[d[2] for d in DIAGRAMMERS])
def test_a_diagrammer_hands_its_role_chain_and_keeps_its_label(module, run, role, label, reply, mock_llm):
    _seed_prd("s-chain")
    mock_llm.set_json_response(reply)
    run(session_id="s-chain")
    call = mock_llm.mock.call_args
    assert call.args[2] == build_fallback_chain(role)
    assert call.kwargs["agent_name"] == label


@pytest.mark.parametrize("module,run,role,label,reply", DIAGRAMMERS, ids=[d[2] for d in DIAGRAMMERS])
def test_a_diagrammer_no_longer_replaces_an_empty_chain_with_a_static_one(
        module, run, role, label, reply, mock_llm, monkeypatch):
    """The `or FALLBACK_CHAIN` clause is gone: whatever the builder returns is what generate_text() gets."""
    _seed_prd("s-empty")
    mock_llm.set_json_response(reply)
    monkeypatch.setattr("eo.dynamic_chain.build_fallback_chain", lambda role_name, *a, **k: [])
    run(session_id="s-empty")
    assert mock_llm.mock.call_args.args[2] == []


# ---------------------------------------------------------------------------
# The skill library's condensation call
# ---------------------------------------------------------------------------

@pytest.fixture
def condense_call(monkeypatch):
    """ensure_skill_for_task() up to the condensation call: no stored match, one research source."""
    from agents import web_researcher

    monkeypatch.setattr(skill_library, "get_relevant_skill", lambda text: "")
    monkeypatch.setattr(web_researcher, "run",
                        MagicMock(return_value={"sources": [{"title": "t", "snippet": "s"}]}))
    generate = MagicMock(return_value="NONE")  # "NONE" ends the call before anything is written
    monkeypatch.setattr(skill_library, "generate_text", generate)
    return generate


def test_the_condensation_call_uses_the_skill_library_role_chain(condense_call):
    assert skill_library.ensure_skill_for_task("a totally novel task") == ""
    condense_call.assert_called_once()
    assert condense_call.call_args.kwargs["chain"] == build_fallback_chain("skill_library")


def test_the_condensation_call_keeps_its_usage_label(condense_call):
    skill_library.ensure_skill_for_task("a totally novel task")
    assert condense_call.call_args.kwargs["agent_name"] == "skill_library:condense"


def test_the_condensation_call_takes_whatever_the_builder_returns(condense_call, monkeypatch):
    monkeypatch.setattr("eo.dynamic_chain.build_fallback_chain", lambda role_name, *a, **k: [])
    skill_library.ensure_skill_for_task("a totally novel task")
    assert condense_call.call_args.kwargs["chain"] == []
