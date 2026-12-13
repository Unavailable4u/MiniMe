"""
tests/unit/test_pv11b_chains.py -- PV-11b of the provider consolidation
(research, writing, analysis).

The files of the batch used to name accounts and models themselves. Each now
takes its role's chain from the catalog. Files whose own test file already pins
the chain (documentation_agent, content_adapter_pool's variant writer,
source_manager's chunk worker) are covered there; this file covers the role map,
the preferred-key helper and the other call sites. No test calls a provider.
"""
import json

import pytest

from agents import (
    content_adapter_pool,
    dataset_analyst,
    extraction_table_builder,
    note_table_builder,
    report_writer,
    structure_architect,
)
from eo import model_catalog as mc
from eo.dynamic_chain import build_fallback_chain, build_fallback_chain_preferring
from memory.bus import KEYS, write

ALL_MODEL_IDS = sorted(spec["id"] for spec in mc.MODELS.values())

BATCH_B_ROLES = {
    "report_writer": "work", "documentation_agent": "work", "dataset_analyst": "work",
    "structure_architect": "work", "content_writer": "work",
    "extraction_table_builder": "work", "note_table_builder": "work",
    "correction_locator": "work", "source_manager": "work", "source_planner_lean": "work",
    "source_quality_flagger": "fast", "overlapping_checker": "fast",
}


def _models(chain):
    return [step["model"] for step in chain]


@pytest.mark.parametrize("role,slot", sorted(BATCH_B_ROLES.items()))
def test_each_role_of_the_batch_has_its_slot(role, slot):
    assert mc.ROLE_TO_SLOT[role] == slot
    assert mc.slot_for_role(role) == slot


# ---------------------------------------------------------------------------
# build_fallback_chain_preferring
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("key,pool", [
    ("PROD_GROQ_120B_KEY_2", "groq-120b"),
    ("PROD_ANTHROPIC_KEY_2", "anthropic"),
    ("PROD_GEMINI_KEY_2", "gemini"),
])
def test_a_slot_pool_key_goes_first_and_every_model_stays(key, pool):
    chain = build_fallback_chain_preferring("report_writer", key)
    assert chain[0]["pool"] == pool
    assert chain[0]["key_env"] == key
    assert sorted(_models(chain)) == ALL_MODEL_IDS
    rest = [model for model in _models(build_fallback_chain("report_writer")) if model != chain[0]["model"]]
    assert _models(chain)[1:] == rest


def test_a_tail_pool_key_does_not_move_its_model_up():
    chain = build_fallback_chain_preferring("report_writer", "PROD_GROQ_20B_KEY_2")
    assert _models(chain) == _models(build_fallback_chain("report_writer"))
    assert [step["key_env"] for step in chain if step["pool"] == "groq-20b"] == ["PROD_GROQ_20B_KEY_2"]


def test_an_old_key_name_is_resolved():
    chain = build_fallback_chain_preferring("report_writer", "GEMINI_API_KEY_14")
    assert chain[0]["pool"] == "gemini"
    assert chain[0]["key_env"] == "PROD_GEMINI_KEY_1"


@pytest.mark.parametrize("key", [None, "", "KEY_A", "PERPLEXITY_API_KEY", 3])
def test_a_missing_or_unknown_name_leaves_the_chain_as_it_is(key):
    assert build_fallback_chain_preferring("report_writer", key) == build_fallback_chain("report_writer")


# ---------------------------------------------------------------------------
# Call sites. All work-slot roles have identical chains, so a spy on the role
# name is what catches a module wired to the wrong role.
# ---------------------------------------------------------------------------

@pytest.fixture
def roles_asked(monkeypatch):
    asked = []
    real = build_fallback_chain

    def _spy(role, *args, **kwargs):
        asked.append(role)
        return real(role, *args, **kwargs)

    monkeypatch.setattr("eo.dynamic_chain.build_fallback_chain", _spy)
    return asked


def test_report_writer_asks_for_its_role(mock_llm, roles_asked):
    write(KEYS["fixed_code"], {"m": "x = 1"})
    mock_llm.set_response("report")
    report_writer.run_report_writer()
    assert roles_asked == ["report_writer"]
    assert mock_llm.mock.call_args.args[2] == build_fallback_chain("report_writer")


def test_dataset_analyst_asks_for_its_role(mock_llm, roles_asked, monkeypatch, tmp_path):
    monkeypatch.setattr(dataset_analyst, "_run_one_module", lambda name, data: (name, {"passed": True, "stdout": ""}))
    path = tmp_path / "data.csv"
    path.write_text("a\n1\n", encoding="utf-8")
    mock_llm.set_response("print('x')")
    dataset_analyst.run(dataset_path=str(path))
    assert roles_asked == ["dataset_analyst"]


def test_structure_architect_chain_keeps_its_timeout(mock_llm, roles_asked):
    mock_llm.set_response(json.dumps({"operations": []}))
    structure_architect.run_structure_architect(task_text="organise my notes")
    chain = mock_llm.mock.call_args.args[2]
    assert roles_asked == ["structure_architect"]
    assert chain == [{**step, "timeout": 30} for step in build_fallback_chain("structure_architect")]


def test_the_brief_fallback_asks_for_the_content_writer_chain(mock_llm, roles_asked):
    mock_llm.set_json_response({"core_message": "m", "platforms": ["twitter"]})
    content_adapter_pool._derive_brief_from_task_text("announce")
    assert roles_asked == ["content_writer"]
    assert mock_llm.mock.call_args.args[2] == build_fallback_chain("content_writer")


def test_an_extraction_worker_hands_over_its_preferred_chain(mock_llm, roles_asked):
    mock_llm.set_json_response({})
    extraction_table_builder._extract_one_paper({"title": "t"}, "PROD_GEMINI_KEY_1", 1)
    assert roles_asked == ["extraction_table_builder"]
    assert mock_llm.mock.call_args.args[2] == build_fallback_chain_preferring(
        "extraction_table_builder", "PROD_GEMINI_KEY_1")


def test_a_note_table_worker_hands_over_its_preferred_chain(mock_llm, roles_asked):
    mock_llm.set_json_response({})
    note_table_builder._extract_one_item("n1", "t", "c", "PROD_ANTHROPIC_KEY_1", ["field"])
    assert roles_asked == ["note_table_builder"]
    assert mock_llm.mock.call_args.args[2] == build_fallback_chain_preferring(
        "note_table_builder", "PROD_ANTHROPIC_KEY_1")


@pytest.mark.parametrize("module", [extraction_table_builder, note_table_builder])
def test_the_table_builders_name_no_models(module):
    assert not hasattr(module, "MODELS")
