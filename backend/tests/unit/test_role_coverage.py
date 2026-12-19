"""
tests/unit/test_role_coverage.py -- PV-12 of the provider consolidation (role coverage).

No agent is pinned to a model (PD-11): a role runs on its slot's preferred models and then on every
other catalog model. A role the catalog does not know still runs (on the `work` slot, with one
warning, never an error), but a NEW agent should get a deliberate preferred model. This test fails
CI when a role passed to a chain builder is missing from eo/model_catalog.py's ROLE_TO_SLOT, so
adding an agent forces one line in the catalog.

It is the guide's grep done in Python (the grep only sees string literals):

    grep -rhoE 'build_fallback_chain(_excluding)?\\(\\s*"[^"]+"' --include=*.py backend

For every call of build_fallback_chain, build_fallback_chain_excluding,
build_fallback_chain_preferring or build_voter_chain in a non-test module, the first argument is
read from the source: a string literal as written, a name as the string constant of that name in the
same module (the `ROLE_TAG = "..."` convention). A role that is only known at run time (the role
parameter of eo/panel.py's _member_chain, the hired roles of agents/generic_worker.py) cannot be read
from the source; the Panel's members are listed in PANEL_ROLES below, the hired roles are the
"unknown role runs on work" case.
"""
import ast
import pathlib

import pytest

from eo import model_catalog as mc

BACKEND = pathlib.Path(__file__).resolve().parents[2]
BUILDERS = {
    "build_fallback_chain", "build_fallback_chain_excluding",
    "build_fallback_chain_preferring", "build_voter_chain",
}
SKIPPED_PARTS = {"tests", ".venv", "venv", "node_modules", "__pycache__", "site-packages"}
# roles eo/panel.py hands to _member_chain / build_fallback_chain at run time
PANEL_ROLES = {"panel_member_b", "panel_member_c", "panel_brief_writer"}


def _module_constants(tree: ast.AST) -> dict:
    """{NAME: "text"} for the module-level `NAME = "text"` assignments."""
    constants = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    constants[target.id] = node.value.value
    return constants


def _builder_name(call: ast.Call):
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def roles_in_source(source: str) -> set:
    """The roles one module's source passes to a chain builder (see the module docstring)."""
    tree = ast.parse(source)
    constants = _module_constants(tree)
    roles = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or _builder_name(node) not in BUILDERS or not node.args:
            continue
        first = node.args[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            roles.add(first.value)
        elif isinstance(first, ast.Name) and first.id in constants:
            roles.add(constants[first.id])
    return roles


def roles_in_code() -> dict:
    """{role: sorted list of the files that pass it to a chain builder}."""
    found = {}
    for path in sorted(BACKEND.rglob("*.py")):
        rel = path.relative_to(BACKEND)
        if SKIPPED_PARTS & set(rel.parts):
            continue
        try:
            source = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if not any(name in source for name in BUILDERS):
            continue
        for role in roles_in_source(source):
            found.setdefault(role, []).append(rel.as_posix())
    return found


def missing_roles(roles, role_to_slot) -> list:
    return sorted(role for role in roles if role not in role_to_slot)


def _describe(found: dict, missing: list) -> str:
    return "; ".join(f"{role} (used in {', '.join(found.get(role, ['?']))})" for role in missing)


# ---------------------------------------------------------------------------
# The check
# ---------------------------------------------------------------------------

def test_every_role_passed_to_a_chain_builder_has_a_slot():
    found = roles_in_code()
    missing = missing_roles(found, mc.ROLE_TO_SLOT)
    assert not missing, (
        "add each of these roles to ROLE_TO_SLOT in eo/model_catalog.py (a role without a slot still "
        "runs, on the `work` slot, but a new agent gets a deliberate preferred model): " + _describe(found, missing)
    )


def test_the_panel_roles_have_a_slot():
    assert not missing_roles(PANEL_ROLES, mc.ROLE_TO_SLOT)


def test_every_slot_in_the_role_map_exists():
    assert {slot for slot in mc.ROLE_TO_SLOT.values()} <= set(mc.SLOTS)


# ---------------------------------------------------------------------------
# The check itself works
# ---------------------------------------------------------------------------

def test_the_scan_finds_the_roles_of_the_agents():
    found = roles_in_code()
    # a literal in a call, a ROLE_TAG constant, a preferring call and the voter builder's caller
    for role in ("architecture_diagrammer", "verifier", "implementer", "fixer", "security_reviewer", "skill_library"):
        assert role in found, role
    assert len(found) >= 25  # a scan that finds almost nothing is a scan that is broken


def test_it_fails_when_a_role_is_removed_from_the_map():
    """The guide's scratch-copy check, done on a copy of the map instead of a copy of the repo."""
    found = roles_in_code()
    assert "verifier" in found
    scratch = {role: slot for role, slot in mc.ROLE_TO_SLOT.items() if role != "verifier"}
    assert missing_roles(found, scratch) == ["verifier"]
    assert missing_roles(found, mc.ROLE_TO_SLOT) == missing_roles(found, dict(mc.ROLE_TO_SLOT))


@pytest.mark.parametrize("source,expected", [
    ('x = build_fallback_chain("alpha")', {"alpha"}),
    ('import m\nm.build_fallback_chain_excluding("beta", [])', {"beta"}),
    ('ROLE_TAG = "gamma"\nbuild_fallback_chain_preferring(ROLE_TAG, "K")', {"gamma"}),
    ('build_voter_chain("delta", 0)', {"delta"}),
    ('def f(role):\n    return build_fallback_chain(role)', set()),   # known only at run time: not readable
    ('other_function("epsilon")', set()),
])
def test_the_reader_handles_each_way_a_role_is_passed(source, expected):
    assert roles_in_source(source) == expected


# ---------------------------------------------------------------------------
# A role the catalog does not know still runs
# ---------------------------------------------------------------------------

def test_a_brand_new_role_runs_on_the_work_slot():
    assert "brand_new_role" not in mc.ROLE_TO_SLOT
    assert mc.slot_for_role("brand_new_role") == "work"
