"""
tests/unit/test_pv11c_chains.py -- PV-11c of the provider consolidation (code).

The files of the batch used to name accounts and models themselves. Each now
takes its role's chain from the catalog. This file covers the role map, the
order-keeping form of the preferred-key helper, and which role and key order
each call site asks for. No test calls a provider.
"""
import json

import pytest

from agents import (
    code_writer_lean,
    code_writers,
    dependency_mapper,
    deploy_config_writer,
    fixer_pool,
    performance_reviewer,
    reviewer,
    reviewer_fixer_lean,
    security_scanner,
    test_writer as test_writer_agent,  # an alias: pytest would collect the module name
)
from eo import model_catalog as mc
from eo.dynamic_chain import build_fallback_chain, build_fallback_chain_preferring
from memory.bus import KEYS, write

BATCH_C_ROLES = (
    "code_writer_lean", "implementer", "test_writer", "fixer", "deploy_config_writer",
    "verifier", "reviewer_fixer_lean", "security_reviewer", "performance_reviewer",
    "dependency_mapper",
)


def _models(chain):
    return [step["model"] for step in chain]


def _code_order():
    return [mc.MODELS[key]["id"] for key in mc.SLOTS["code"]]


@pytest.mark.parametrize("role", BATCH_C_ROLES)
def test_each_role_of_the_batch_is_on_the_code_slot(role):
    assert mc.slot_for_role(role) == "code"
    assert mc.ROLE_TO_SLOT[role] == "code"
    assert _models(build_fallback_chain(role))[:len(mc.SLOTS["code"])] == _code_order()


@pytest.mark.parametrize("key,pool", [
    ("PROD_GROQ_120B_KEY_2", "groq-120b"),
    ("PROD_GEMINI_KEY_2", "gemini"),
])
def test_move_first_false_sets_the_key_and_keeps_the_slot_order(key, pool):
    chain = build_fallback_chain_preferring("implementer", key, move_first=False)
    assert _models(chain) == _models(build_fallback_chain("implementer"))
    assert [step["key_env"] for step in chain if step["pool"] == pool] == [key]


# ---------------------------------------------------------------------------
# Call sites. Every role of the batch has the same chain, so a spy on the role
# name is what catches a module wired to the wrong role.
# ---------------------------------------------------------------------------

@pytest.fixture
def roles_asked(monkeypatch):
    asked = []

    def _spy(role, *args, **kwargs):
        asked.append(role)
        return [{"provider": "groq", "model": "m", "pool": "groq-120b", "key_env": "K"}]

    monkeypatch.setattr("eo.dynamic_chain.build_fallback_chain", _spy)
    return asked


def _seed():
    write(KEYS["module_specs"], {"modules": [{"name": "mod_a"}]})
    write(KEYS["submitted_code"], {"mod_a": {"language": "python", "code": "print('a')"}})
    write(KEYS["review_notes"], {"issues": [], "summary": ""})


SPEC = {"name": "greeter", "description": "prints hi", "language": "python"}
MODULE = {"name": "greeter", "language": "python", "code": "print('hi')"}

CALL_SITES = [
    ("code_writer_lean", lambda: code_writer_lean.run(module_spec=SPEC), "print('hi')"),
    ("reviewer_fixer_lean", lambda: reviewer_fixer_lean.run(module=MODULE),
     json.dumps({"issues_found": [], "code": "x"})),
    ("implementer", lambda: code_writers.run(), "print('a')"),
    ("fixer", lambda: fixer_pool.run_fixer_pool(), json.dumps({})),
    # "verifier" (the reviewer committee) moved to the vote slots in PV-12; see test_pv12_committees.py
    ("test_writer", lambda: test_writer_agent.run(), json.dumps({"mod_a": "assert True"})),
    ("deploy_config_writer", lambda: deploy_config_writer.run_deploy_config_writer(),
     json.dumps({"platform": "render", "config_filename": "render.yaml", "config_content": "x", "reason": "y"})),
    ("dependency_mapper", lambda: dependency_mapper.run(), json.dumps({"mod_a": {"depends_on": []}})),
    ("performance_reviewer", lambda: performance_reviewer.run(), json.dumps({"mod_a": []})),
]


@pytest.mark.parametrize("role,call,reply", CALL_SITES, ids=[c[0] for c in CALL_SITES])
def test_each_call_site_asks_for_its_own_role(role, call, reply, fake_bus, mock_llm, roles_asked, monkeypatch):
    _seed()
    # performance_reviewer profiles only a module that passed, in a sandbox
    write(KEYS["test_results"], {"mod_a": {"passed": True}})
    monkeypatch.setattr(performance_reviewer, "_run_one_module",
                        lambda *a, **k: ("mod_a", {"passed": True, "stdout": "{}", "stderr": "", "error": None}))
    mock_llm.set_response(reply)
    call()
    assert roles_asked and set(roles_asked) == {role}


def test_the_scanner_asks_for_the_security_reviewer_role(fake_bus, mock_llm, mock_static_scan, roles_asked):
    _seed()
    mock_static_scan.set_findings([{"severity": "critical", "description": "secret", "source": "gitleaks"}])
    mock_llm.set_response(json.dumps({"findings": []}))
    security_scanner.run()
    assert roles_asked and set(roles_asked) == {"security_reviewer"}


def test_dependency_mapper_asks_for_json_on_every_step(fake_bus, mock_llm):
    _seed()
    mock_llm.set_response(json.dumps({"mod_a": {"depends_on": []}}))
    dependency_mapper.run()
    chain = mock_llm.mock.call_args.args[2]
    assert _models(chain) == _models(build_fallback_chain("dependency_mapper"))
    assert all(step["json_mode"] is True for step in chain)


@pytest.mark.parametrize("call", [code_writers.run], ids=["code_writers"])  # the reviewer left in PV-12 (vote slots)
def test_keys_picked_by_rotation_do_not_reorder_the_slot(call, fake_bus, mock_llm):
    _seed()
    mock_llm.set_response(json.dumps({"issues": [], "summary": "ok"}))
    call()
    chains = [c.args[2] for c in mock_llm.mock.call_args_list]
    assert chains and all(_models(chain)[:len(mc.SLOTS["code"])] == _code_order() for chain in chains)


@pytest.mark.parametrize("call", [code_writers.run, reviewer.run_reviewer, fixer_pool.run_fixer_pool],
                         ids=["code_writers", "reviewer", "fixer_pool"])
def test_a_key_override_moves_its_model_first(call, fake_bus, mock_llm):
    _seed()
    mock_llm.set_response(json.dumps({"issues": [], "summary": "ok"}))
    call(key_override="PROD_GEMINI_KEY_2")
    firsts = [c.args[2][0] for c in mock_llm.mock.call_args_list]
    assert firsts and all(step["pool"] == "gemini" and step["key_env"] == "PROD_GEMINI_KEY_2" for step in firsts)


def test_the_spec_fallback_of_code_writers_uses_the_role_chain(fake_bus, mock_llm):
    mock_llm.set_response(json.dumps({"modules": [{"name": "main"}]}))
    code_writers._derive_specs_from_task_text("print hi")
    assert mock_llm.mock.call_args.args[2] == build_fallback_chain("implementer")
