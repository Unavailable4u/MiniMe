"""
tests/unit/test_pv12_committees.py -- PV-12 of the provider consolidation (committees).

The point of a committee is independent opinions, so its voters must not all be one model.
Voter i of the reviewer committee now takes the chain of slot vote-a / vote-b / vote-c (i mod 3):
gpt-oss-120b, Haiku and Gemini in turn as the FIRST choice, every chain still ending with every
other catalog model. Committee sizes (3, or 5 when expanded) and the consensus rule are unchanged.
The four private worker pickers are gone; they wrap eo/worker_pool.py. No test calls a provider.
"""
import json
import threading

import pytest

from agents import extraction_table_builder, note_table_builder, reviewer, security_scanner
from eo import model_catalog as mc
from eo.dynamic_chain import build_fallback_chain, build_voter_chain, vote_slot
from memory.bus import KEYS, write

GROQ_120B = mc.MODELS["gpt-oss-120b"]["id"]
HAIKU = mc.MODELS["haiku-5-5"]["id"]
GEMINI = mc.MODELS["gemini-3-1-flash-lite"]["id"]
ALL_MODELS = {spec["id"] for spec in mc.MODELS.values()}


def _models(chain):
    return [step["model"] for step in chain]


def _seed():
    write(KEYS["submitted_code"], {"mod_a": {"language": "python", "code": "print('a')"}})


def _chains_by_voter(mock_llm):
    """{'reviewer_1': chain, ...} from the calls the committee made."""
    return {call.kwargs["agent_name"]: call.args[2] for call in mock_llm.mock.call_args_list}


# ---------------------------------------------------------------------------
# The rotation
# ---------------------------------------------------------------------------

def test_the_voter_slot_rotates_a_b_c():
    assert [vote_slot(i) for i in range(7)] == [
        "vote-a", "vote-b", "vote-c", "vote-a", "vote-b", "vote-c", "vote-a",
    ]


@pytest.mark.parametrize("index,first", [(0, GROQ_120B), (1, HAIKU), (2, GEMINI), (3, GROQ_120B), (4, HAIKU)])
def test_each_voter_starts_on_its_own_family(index, first):
    assert build_voter_chain("verifier", index)[0]["model"] == first


@pytest.mark.parametrize("index", range(6))
def test_a_voter_chain_is_the_slot_chain_and_ends_with_every_other_model(index):
    chain = build_voter_chain("verifier", index)
    assert chain == mc.slot_chain(vote_slot(index), "verifier")
    assert len(_models(chain)) == len(set(_models(chain)))  # no model twice
    assert set(_models(chain)) == ALL_MODELS  # none skipped, none missing
    assert [step["effort_class"] for step in chain] == ["heavy"] * len(chain)


def test_three_voters_use_three_providers_first():
    firsts = [build_voter_chain("verifier", i)[0] for i in range(3)]
    assert {step["provider"] for step in firsts} == {"groq", "anthropic", "gemini"}


def test_an_unknown_key_name_leaves_the_voter_chain_alone():
    assert build_voter_chain("verifier", 1, "NOT_A_KEY_NAME") == build_voter_chain("verifier", 1)


def test_move_first_false_only_sets_the_hint():
    chain = build_voter_chain("verifier", 1, "PROD_GEMINI_KEY_2", move_first=False)
    assert _models(chain) == _models(build_voter_chain("verifier", 1))
    assert [step["key_env"] for step in chain if step["pool"] == "gemini"] == ["PROD_GEMINI_KEY_2"]


def test_move_first_true_moves_the_override_model_first():
    chain = build_voter_chain("verifier", 0, "PROD_GEMINI_KEY_2", move_first=True)
    assert chain[0]["pool"] == "gemini" and chain[0]["key_env"] == "PROD_GEMINI_KEY_2"
    assert set(_models(chain)) == ALL_MODELS


# ---------------------------------------------------------------------------
# The reviewer committee
# ---------------------------------------------------------------------------

def test_the_default_committee_has_three_voters_on_three_families(fake_bus, mock_llm):
    _seed()
    mock_llm.set_response(json.dumps({"issues": [], "summary": "ok"}))
    reviewer.run_reviewer()
    chains = _chains_by_voter(mock_llm)
    assert sorted(chains) == ["reviewer_1", "reviewer_2", "reviewer_3"]
    assert [chains[name][0]["model"] for name in sorted(chains)] == [GROQ_120B, HAIKU, GEMINI]
    assert len({chain[0]["provider"] for chain in chains.values()}) >= 2


def test_the_expanded_committee_has_five_voters_and_keeps_rotating(fake_bus, mock_llm):
    _seed()
    mock_llm.set_response(json.dumps({"issues": [], "summary": "ok"}))
    reviewer.run_reviewer(expanded=True)
    chains = _chains_by_voter(mock_llm)
    assert sorted(chains) == [f"reviewer_{i}" for i in range(1, 6)]
    assert [chains[f"reviewer_{i}"][0]["model"] for i in range(1, 6)] == [GROQ_120B, HAIKU, GEMINI, GROQ_120B, HAIKU]


def test_every_voter_chain_ends_with_every_other_model(fake_bus, mock_llm):
    _seed()
    mock_llm.set_response(json.dumps({"issues": [], "summary": "ok"}))
    reviewer.run_reviewer(expanded=True)
    for chain in _chains_by_voter(mock_llm).values():
        assert set(_models(chain)) == ALL_MODELS


def test_the_agent_names_are_unchanged(fake_bus, mock_llm):
    _seed()
    mock_llm.set_response(json.dumps({"issues": [], "summary": "ok"}))
    reviewer.run_reviewer()
    assert set(_chains_by_voter(mock_llm)) == {"reviewer_1", "reviewer_2", "reviewer_3"}


def test_a_key_override_still_moves_its_model_first_for_every_voter(fake_bus, mock_llm):
    _seed()
    mock_llm.set_response(json.dumps({"issues": [], "summary": "ok"}))
    reviewer.run_reviewer(key_override="PROD_ANTHROPIC_KEY_2")
    chains = _chains_by_voter(mock_llm)
    assert len(chains) == 1  # a single override is a single voter, as before
    (chain,) = chains.values()
    assert chain[0]["provider"] == "anthropic" and chain[0]["key_env"] == "PROD_ANTHROPIC_KEY_2"


def test_the_consensus_rule_is_unchanged():
    votes = ["fixer", None, "fixer", "planner", None]
    assert reviewer._merge_next_destinations(votes) == "fixer"  # a majority wins
    assert reviewer._merge_next_destinations([None, None, None]) is None  # all DONE
    assert reviewer._merge_next_destinations([None, "a", "b"]) == "a"  # no majority: first non-DONE by worker order


def test_a_voter_whose_first_model_is_down_still_answers(fake_bus, monkeypatch):
    """The fake walks the chain it is given like generate_text() does: a step of an unhealthy model
    fails, the next one answers. Every voter has other families behind its first choice."""
    _seed()
    down = {GROQ_120B}
    answered_by = {}
    lock = threading.Lock()

    def _walk(system_prompt, user_content, chain, agent_name="Agent", **kwargs):
        for step in chain:
            if step["model"] in down:
                continue
            with lock:
                answered_by[agent_name] = step["model"]
            return json.dumps({"issues": [], "summary": "ok"})
        raise RuntimeError("every model failed")

    monkeypatch.setattr(reviewer, "generate_text", _walk)
    notes = reviewer.run_reviewer(expanded=True)
    assert sorted(answered_by) == [f"reviewer_{i}" for i in range(1, 6)]
    assert GROQ_120B not in answered_by.values()
    assert "summary" in notes and "next_destination" in notes  # the five answers were merged as usual


def test_a_voter_still_answers_when_only_one_model_is_left(fake_bus, monkeypatch):
    _seed()
    answered_by = {}
    lock = threading.Lock()

    def _walk(system_prompt, user_content, chain, agent_name="Agent", **kwargs):
        for step in chain:
            if step["model"] == GEMINI:
                with lock:
                    answered_by[agent_name] = step["model"]
                return json.dumps({"issues": [], "summary": "ok"})
        raise RuntimeError("every model failed")

    monkeypatch.setattr(reviewer, "generate_text", _walk)
    reviewer.run_reviewer()
    assert set(answered_by.values()) == {GEMINI} and len(answered_by) == 3


# ---------------------------------------------------------------------------
# The private pickers are gone
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("module", [reviewer, extraction_table_builder, note_table_builder, security_scanner],
                         ids=lambda m: m.__name__.split(".")[-1])
def test_the_modules_select_workers_through_worker_pool(module, monkeypatch):
    from eo import worker_pool

    asked = []

    def _spy(role_tag, worker_count, key_override=None, session_id=None, agent_name=None):
        asked.append((role_tag, worker_count, key_override))
        return ["K"] * max(0, worker_count)

    monkeypatch.setattr(module, "_select_workers_for_role", _spy)
    assert module._select_workers(4) == ["K"] * 4
    assert asked == [(module.ROLE_TAG, 4, None)]
    assert module._select_workers.__module__ == module.__name__
    assert callable(worker_pool._select_workers)


# ---------------------------------------------------------------------------
# A role the catalog does not know still runs
# ---------------------------------------------------------------------------

def test_an_unknown_role_runs_on_the_work_slot():
    assert mc.slot_for_role("brand_new_role") == "work"


def test_an_unknown_role_gets_the_work_chain_and_never_raises():
    chain = build_fallback_chain("brand_new_role")
    assert _models(chain)[:len(mc.SLOTS["work"])] == [mc.MODELS[key]["id"] for key in mc.SLOTS["work"]]
    assert set(_models(chain)) == ALL_MODELS
