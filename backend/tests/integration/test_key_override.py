"""
tests/integration/test_key_override.py — Part 5 checklist item 3
Verifies code_writers.py, fixer_pool.py, reviewer.py, security_scanner.py
each honor key_override (None / single string / list).

PV-11c: all four take their role's chain from the catalog. A key_override is a
preference (PD-11): the named key's model goes first and carries that key. A
name the catalog does not know is ignored with a warning, never an error.

Run standalone:
    python -m pytest tests/integration/test_key_override.py -v
"""
from agents import code_writers, fixer_pool, reviewer, security_scanner
from eo.dynamic_chain import build_fallback_chain
from eo.worker_pool import _eligible_pool as _wp_eligible_pool
from memory.bus import KEYS, write


def _fake_generate_text(system_prompt, user_content, chain, agent_name=None,
                         session_id=None, **kwargs):
    """Same response heuristic the original file used -- just enough
    per-agent JSON shape for each module's own parser to accept without
    error. We only care WHICH account got called, not response quality."""
    if "findings" in system_prompt.lower():
        return '{"findings": []}'
    if "issues" in system_prompt.lower():
        return '{"issues": [], "summary": "ok"}'
    if "module_name" in system_prompt:
        return '{"mod": {"language": "python", "code": "print(1)"}}'
    return "print('hello')"


def chain_primary(call):
    """Only chain[0] (the primary) is actually used when it succeeds --
    later chain entries are unreached fallback candidates. generate_text
    is always called positionally as (system_prompt, user_content, chain,
    ...) by all four modules under test, so chain is call.args[2]."""
    chain = call.args[2]
    return chain[0]["key_env"]


def setup_common_memory():
    write(KEYS["module_specs"], {"modules": [{"name": "mod_a"}, {"name": "mod_b"}]})
    write(KEYS["submitted_code"], {
        "mod_a": {"language": "python", "code": "print('a')"},
        "mod_b": {"language": "python", "code": "print('b')"},
    })
    write(KEYS["review_notes"], {"issues": [], "summary": ""})


def _calls(mock_llm):
    return [c for c in mock_llm.mock.call_args_list]


# --- code_writers ---
def test_code_writers_none_uses_default_pool(mock_llm):
    mock_llm.mock.side_effect = _fake_generate_text
    setup_common_memory()
    code_writers.run(key_override=None)
    used = {chain_primary(c) for c in _calls(mock_llm)}
    assert used <= set(_wp_eligible_pool("implementer")), used
    assert used

def test_code_writers_single_override(mock_llm):
    mock_llm.mock.side_effect = _fake_generate_text
    setup_common_memory()
    code_writers.run(key_override="PROD_GEMINI_KEY_2")
    used = {chain_primary(c) for c in _calls(mock_llm)}
    assert used == {"PROD_GEMINI_KEY_2"}, used

def test_code_writers_list_override(mock_llm):
    mock_llm.mock.side_effect = _fake_generate_text
    setup_common_memory()
    code_writers.run(key_override=["PROD_GROQ_120B_KEY_2", "PROD_ANTHROPIC_KEY_2"])
    used = {chain_primary(c) for c in _calls(mock_llm)}
    assert used <= {"PROD_GROQ_120B_KEY_2", "PROD_ANTHROPIC_KEY_2"}, used


# --- fixer_pool ---
def test_fixer_pool_none_uses_default_pool(mock_llm):
    mock_llm.mock.side_effect = _fake_generate_text
    setup_common_memory()
    fixer_pool.run_fixer_pool(key_override=None)
    chains = [c.args[2] for c in _calls(mock_llm)]
    assert chains and all(chain == build_fallback_chain("fixer") for chain in chains)

def test_fixer_pool_single_override(mock_llm):
    mock_llm.mock.side_effect = _fake_generate_text
    setup_common_memory()
    fixer_pool.run_fixer_pool(key_override="PROD_GEMINI_KEY_2")
    used = {chain_primary(c) for c in _calls(mock_llm)}
    assert used == {"PROD_GEMINI_KEY_2"}, used

def test_fixer_pool_list_override(mock_llm):
    mock_llm.mock.side_effect = _fake_generate_text
    setup_common_memory()
    fixer_pool.run_fixer_pool(key_override=["PROD_GROQ_120B_KEY_2", "PROD_ANTHROPIC_KEY_2"])
    used = {chain_primary(c) for c in _calls(mock_llm)}
    assert used <= {"PROD_GROQ_120B_KEY_2", "PROD_ANTHROPIC_KEY_2"}, used


# --- reviewer ---
def test_reviewer_none_uses_default_pool(mock_llm):
    mock_llm.mock.side_effect = _fake_generate_text
    setup_common_memory()
    reviewer.run_reviewer(key_override=None)
    used = {chain_primary(c) for c in _calls(mock_llm)}
    assert used <= set(_wp_eligible_pool("verifier")), used

def test_reviewer_single_override(mock_llm):
    mock_llm.mock.side_effect = _fake_generate_text
    setup_common_memory()
    reviewer.run_reviewer(key_override="PROD_GEMINI_KEY_2")
    used = {chain_primary(c) for c in _calls(mock_llm)}
    assert used == {"PROD_GEMINI_KEY_2"}, used

def test_reviewer_list_override(mock_llm):
    mock_llm.mock.side_effect = _fake_generate_text
    setup_common_memory()
    reviewer.run_reviewer(key_override=["PROD_GROQ_120B_KEY_2", "PROD_ANTHROPIC_KEY_2"])
    used = {chain_primary(c) for c in _calls(mock_llm)}
    assert used <= {"PROD_GROQ_120B_KEY_2", "PROD_ANTHROPIC_KEY_2"}, used


# --- security_scanner ---
# B2: security_scanner.run() now runs a real static scan (Gitleaks/Semgrep,
# agents/static_scan.py) before ever calling the LLM, and skips the LLM
# call entirely for a module the tools found clean (see security_scanner's
# _scan_one()). mock_static_scan stands in for that step here so each of
# these tests' modules has something to summarize -- without it, `used`
# would be empty and the *_single_override strict-equality assertion below
# would fail even though key-selection itself is working correctly.
_ONE_TOOL_FINDING = [{"severity": "critical", "description": "hardcoded secret", "source": "gitleaks"}]


def test_security_scanner_none_uses_default_pool(mock_static_scan, mock_llm):
    mock_static_scan.set_findings(_ONE_TOOL_FINDING)
    mock_llm.mock.side_effect = _fake_generate_text
    setup_common_memory()
    security_scanner.run(key_override=None)
    default = build_fallback_chain("security_reviewer")
    chains = [c.args[2] for c in _calls(mock_llm)]
    assert chains
    assert all([s["model"] for s in chain] == [s["model"] for s in default] for chain in chains)

def test_security_scanner_single_override(mock_static_scan, mock_llm):
    mock_static_scan.set_findings(_ONE_TOOL_FINDING)
    mock_llm.mock.side_effect = _fake_generate_text
    setup_common_memory()
    security_scanner.run(key_override="PROD_GEMINI_KEY_2")
    used = {chain_primary(c) for c in _calls(mock_llm)}
    assert used == {"PROD_GEMINI_KEY_2"}, used

def test_security_scanner_list_override(mock_static_scan, mock_llm):
    mock_static_scan.set_findings(_ONE_TOOL_FINDING)
    mock_llm.mock.side_effect = _fake_generate_text
    setup_common_memory()
    security_scanner.run(key_override=["PROD_GROQ_120B_KEY_2", "PROD_ANTHROPIC_KEY_2"])
    used = {chain_primary(c) for c in _calls(mock_llm)}
    assert used == {"PROD_GROQ_120B_KEY_2", "PROD_ANTHROPIC_KEY_2"}, used

def test_security_scanner_unknown_override_is_ignored_not_an_error(mock_static_scan, mock_llm):
    mock_static_scan.set_findings(_ONE_TOOL_FINDING)
    mock_llm.mock.side_effect = _fake_generate_text
    setup_common_memory()
    result = security_scanner.run(key_override="NOT_A_REAL_ACCOUNT_ID")
    assert set(result) == {"mod_a", "mod_b"}
    chains = [c.args[2] for c in _calls(mock_llm)]
    assert chains and all(chain == build_fallback_chain("security_reviewer") for chain in chains)
