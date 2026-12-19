"""
tests/unit/test_no_legacy_keys.py -- PV-11 of the provider consolidation.

After PV-11 no file names a retired key as code (a string literal or an
identifier; docstrings and comments do not count). Each PV-11 batch appends its
files to CLEAN_FILES, and this test asserts the lint finds nothing in them. The
lint is tests/unit/_legacy_key_lint.py (guide, PV-11).
"""
import pathlib

import pytest

from tests.unit._legacy_key_lint import code_hits

BACKEND = pathlib.Path(__file__).resolve().parents[2]

CLEAN_FILES = [
    # PV-11a, intake and routing
    "eo/sga.py",
    "eo/inspector.py",
    "eo/panel.py",
    "agents/responder.py",
    "agents/idea_planner.py",
    "agents/prompt_writer.py",
    "agents/prompt_writer_lean.py",
    "agents/output_organizer.py",
    "eo/fact_summarizer.py",
    # PV-11b, research, writing, analysis
    "agents/report_writer.py",
    "agents/documentation_agent.py",
    "agents/dataset_analyst.py",
    "agents/structure_architect.py",
    "agents/source_quality_flagger.py",
    "agents/overlapping_checker.py",
    "agents/content_adapter_pool.py",
    "agents/extraction_table_builder.py",
    "agents/note_table_builder.py",
    "agents/correction_locator.py",
    "agents/source_manager.py",
    "agents/source_planner_lean.py",
    # PV-11c, code
    "agents/code_writer_lean.py",
    "agents/code_writers.py",
    "agents/test_writer.py",
    "agents/fixer_pool.py",
    "agents/deploy_config_writer.py",
    "agents/reviewer.py",
    "agents/reviewer_fixer_lean.py",
    "agents/security_scanner.py",
    "agents/performance_reviewer.py",
    "agents/dependency_mapper.py",
    # PV-11d, hardware
    "agents/part_price_finder.py",
    "eo/hw_reference.py",
    "agents/hardware_speccer.py",
    "eo/mech_mass.py",
    "eo/mech_motion.py",
    "eo/mech_thermal.py",
    "agents/mech_primitive_pool.py",
    "agents/mech_section_pool.py",
    "agents/mech_subsection_pool.py",
    "agents/component_spec_lookup.py",  # DIGIKEY only: _legacy_key_lint.ALLOWED_IN_FILE
    # PV-11e, memory, graph, skills and diagrams
    "eo/knowledge_graph.py",
    "eo/skill_library.py",
    "agents/architecture_diagrammer.py",
    "agents/schema_diagrammer.py",
    # PV-13, the code agent
    "codeagent/providers.py",
    "codeagent/hello.py",
    "codeagent/wiring.py",
    "codeagent/loop.py",
]


@pytest.mark.parametrize("relative_path", CLEAN_FILES)
def test_file_names_no_retired_key_as_code(relative_path):
    path = BACKEND / relative_path
    assert path.is_file(), f"{relative_path} is listed in CLEAN_FILES but does not exist"
    assert code_hits(path) == []


def test_the_lint_itself_finds_what_it_should(tmp_path):
    """Guards the guard: a literal, an identifier and a retired bare name are hits;
    a docstring, a comment and the new names are not."""
    sample = tmp_path / "sample.py"
    sample.write_text(
        '"""Mentions GROQ_API_KEY_7 in a docstring only."""\n'
        "# a comment about MISTRAL_API_KEY\n"
        'A = {"key_env": "OPENROUTER_API_KEY_1"}\n'
        "GROQ_RESERVE_1 = None\n"
        'B = "GROQ_API_KEY"\n'
        'C = "ANTHROPIC_API_KEY"\n'
        'OK = ["PROD_GROQ_120B_KEY_1", "DEV_GROQ_API_KEY", "PERPLEXITY_API_KEY"]\n',
        encoding="utf-8",
    )
    assert sorted(text for _line, text in code_hits(sample)) == sorted([
        "OPENROUTER_API_KEY_1", "GROQ_RESERVE_1", "GROQ_API_KEY", "ANTHROPIC_API_KEY",
    ])


def test_digikey_is_allowed_in_component_spec_lookup_and_nowhere_else(tmp_path):
    """PV-11d: the one exception of the lint. DIGIKEY passes in that file, but a retired
    provider name in the same file, and DIGIKEY in any other file, are still hits."""
    source = (
        'URL = "DIGIKEY_TOKEN_URL"\n'
        'HEADER = "X-DIGIKEY-Client-Id"\n'
        "DIGIKEY_CLIENT_ID = None\n"
        'BAD = "GROQ_API_KEY"\n'
    )
    allowed_dir = tmp_path / "agents"
    allowed_dir.mkdir()
    spec_lookup = allowed_dir / "component_spec_lookup.py"
    spec_lookup.write_text(source, encoding="utf-8")
    other = allowed_dir / "other_agent.py"
    other.write_text(source, encoding="utf-8")

    assert [text for _line, text in code_hits(spec_lookup)] == ["GROQ_API_KEY"]
    assert len(code_hits(other)) == 4
