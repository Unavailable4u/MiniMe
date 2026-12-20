"""
tests/unit/test_no_legacy_keys.py -- PV-11 and PV-17 of the provider consolidation.

After PV-11 no file names a retired key as code (a string literal or an
identifier; docstrings and comments do not count). Each PV-11 batch appended its
files to CLEAN_FILES, and the first test asserts the lint finds nothing in them.

PV-17 is the residue gate: EVERY non-test .py file under backend/ is scanned, not
only the files someone remembered to list. A file may name a retired key only if
tests/unit/_legacy_key_lint.ALLOWED_IN_FILE says so, and the gate fails both
ways: on a hit outside the allowlist, and on an allowlist entry that has no hit
any more (a stale entry would hide the next regression). The lint is
tests/unit/_legacy_key_lint.py (guide, PV-11 and PV-17).
"""
import pathlib

import pytest

from tests.unit._legacy_key_lint import ALL_NAMES, ALLOWED_IN_FILE, code_hits, production_files, residue_report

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


# ---------------------------------------------------------------------------
# PV-17: the residue gate over the whole backend
# ---------------------------------------------------------------------------

def test_no_production_file_outside_the_allowlist_names_a_retired_key():
    """Every non-test .py under backend/ (scripts and evals included). A hit here is a file that
    still reads a retired key variable or provider: move it to the catalog's names, or, only if
    the file is replaced in a named later patch, add it to ALLOWED_IN_FILE with that patch."""
    offenders = residue_report(BACKEND)["offenders"]
    assert offenders == {}, "retired key names used as code: " + "; ".join(
        f"{rel}: {[text for _line, text in hits][:3]}" for rel, hits in sorted(offenders.items()))


def test_every_allowlist_entry_is_still_needed():
    """An entry whose file is gone, or whose names are no longer used, must be deleted: a
    stale entry would let the next regression in that file through."""
    assert residue_report(BACKEND)["stale"] == []


def test_the_gate_scans_the_whole_backend():
    """The scan is not a hand-kept list: it sees the directories that PV-11 never listed."""
    files = production_files(BACKEND)
    assert len(files) > 100
    for expected in ("eo/model_catalog.py", "utils/llm_client.py", "scripts/test_all_keys.py",
                     "evals/promptfoo/providers/role_provider.py", "codeagent/providers.py"):
        assert expected in files
    assert not any(f.startswith("tests/") for f in files)
    assert not any("node_modules" in f.split("/") or "__pycache__" in f.split("/") for f in files)


def test_the_allowlist_is_small_and_names_only_existing_files():
    for rel, names in ALLOWED_IN_FILE.items():
        assert (BACKEND / rel).is_file(), f"{rel} is allowlisted but does not exist"
        assert names == ALL_NAMES or (isinstance(names, tuple) and names), f"{rel}: names must be a non-empty tuple"
    assert [rel for rel, names in ALLOWED_IN_FILE.items() if names == ALL_NAMES] == ["eo/model_catalog.py"]


def _tree(tmp_path, files):
    for rel, source in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
    return tmp_path


def test_the_gate_fails_on_a_hit_outside_the_allowlist(tmp_path):
    root = _tree(tmp_path, {
        "agents/clean.py": 'KEY = "PROD_GROQ_120B_KEY_1"\n',
        "scripts/dirty.py": 'KEY = "GROQ_API_KEY"\n',
        "tests/unit/test_x.py": 'KEY = "GROQ_API_KEY"\n',          # tests are not scanned
        "node_modules/pkg/x.py": 'KEY = "GROQ_API_KEY"\n',           # nor are vendored trees
    })
    report = residue_report(root, table={})
    assert sorted(report["offenders"]) == ["scripts/dirty.py"]
    assert report["stale"] == []


def test_the_gate_fails_on_an_allowlist_entry_with_no_hit(tmp_path):
    root = _tree(tmp_path, {
        "utils/uses_it.py": 'URL = "TAVILY_URL"\n',
        "utils/cleaned_up.py": 'KEY = "PROD_GROQ_120B_KEY_1"\n',
        "utils/half.py": 'URL = "TAVILY_URL"\n',
    })
    table = {
        "utils/uses_it.py": ("TAVILY",),
        "utils/cleaned_up.py": ("TAVILY",),            # no hit at all: stale
        "utils/half.py": ("TAVILY", "EXA_API_KEY"),     # one name used, one not: the unused one is stale
        "utils/gone.py": ("TAVILY",),                   # file missing: stale
    }
    report = residue_report(root, table=table)
    assert report["offenders"] == {}
    assert sorted(report["stale"]) == [
        ("utils/cleaned_up.py", "TAVILY"), ("utils/gone.py", "(file missing)"), ("utils/half.py", "EXA_API_KEY"),
    ]


def test_an_allowed_name_does_not_allow_another_retired_name_in_the_same_file(tmp_path):
    root = _tree(tmp_path, {"utils/web.py": 'A = "TAVILY_URL"\nB = "GROQ_API_KEY"\n'})
    report = residue_report(root, table={"utils/web.py": ("TAVILY",)})
    assert [text for _line, text in report["offenders"]["utils/web.py"]] == ["GROQ_API_KEY"]
    assert report["stale"] == []


def test_a_whole_file_entry_needs_a_hit_too(tmp_path):
    root = _tree(tmp_path, {"eo/model_catalog.py": 'P = "^GROQ_API_KEY$"\n', "eo/other.py": "X = 1\n"})
    assert residue_report(root, table={"eo/model_catalog.py": ALL_NAMES}) == {"offenders": {}, "stale": []}
    root2 = _tree(tmp_path / "second", {"eo/model_catalog.py": "X = 1\n"})
    assert residue_report(root2, table={"eo/model_catalog.py": ALL_NAMES})["stale"] == [("eo/model_catalog.py", ALL_NAMES)]
