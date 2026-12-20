"""
tests/unit/test_agent_prompt_writer_lean.py — Patch 7f-1.

Covers agents/prompt_writer_lean.py: tier-1 pipeline, first step. Things
worth locking down per this module's own docstring/history:

  1. task_text sourcing — an explicit arg is written to tier1_task_text
     and used; omitted, it must be read back off the bus, raising
     ValueError if neither exists (first step of the pipeline).
  2. The CHAIN is a real multi-provider fallback (2x groq + 3x openrouter
     + 1x gemini, six steps, three independent OpenRouter accounts) —
     the 2026-08-12 / Patch 8.8 / OR-3b fixes this file's docstring
     describes, not a single point of failure.
  3. Part 23 fix: conversation context is prepended to what's sent to
     the model, but the raw task text written to tier1_task_text is
     unaffected.
  4. _strip_fences() handles a fenced ```json response correctly.
"""
import json

import pytest

from agents import prompt_writer_lean
from eo.dynamic_chain import build_fallback_chain
from eo.model_catalog import MODELS, slot_for_role
from memory.bus import KEYS, read, write

# ---------------------------------------------------------------------------
# 1. _strip_fences
# ---------------------------------------------------------------------------

class TestStripFences:
    def test_plain_json_passes_through(self):
        raw = '{"name": "x"}'
        assert prompt_writer_lean._strip_fences(raw) == raw

    def test_fenced_json_block_is_unwrapped(self):
        raw = '```json\n{"name": "x"}\n```'
        assert prompt_writer_lean._strip_fences(raw) == '{"name": "x"}'

    def test_bare_fence_without_json_tag(self):
        raw = '```\n{"name": "x"}\n```'
        assert prompt_writer_lean._strip_fences(raw) == '{"name": "x"}'

    def test_strips_surrounding_whitespace(self):
        raw = '   {"name": "x"}   \n'
        assert prompt_writer_lean._strip_fences(raw) == '{"name": "x"}'


# ---------------------------------------------------------------------------
# 2. task_text sourcing
# ---------------------------------------------------------------------------

class TestTaskTextSourcing:
    def test_no_task_text_arg_and_nothing_in_memory_raises(self, fake_bus, mock_llm):
        with pytest.raises(ValueError):
            prompt_writer_lean.run()

    def test_explicit_task_text_is_written_to_memory(self, fake_bus, mock_llm):
        mock_llm.set_json_response({"name": "m", "description": "d", "language": "python",
                                     "inputs": "i", "outputs": "o", "edge_cases": [], "constraints": []})
        prompt_writer_lean.run(task_text="reverse a string")
        assert read(KEYS["tier1_task_text"]) == "reverse a string"

    def test_falls_back_to_stored_task_text_when_none_given(self, fake_bus, mock_llm):
        write(KEYS["tier1_task_text"], "stored task from earlier")
        mock_llm.set_json_response({"name": "m", "description": "d", "language": "python",
                                     "inputs": "i", "outputs": "o", "edge_cases": [], "constraints": []})
        prompt_writer_lean.run()
        user_content = mock_llm.mock.call_args.kwargs["user_content"]
        assert "stored task from earlier" in user_content


# ---------------------------------------------------------------------------
# 3. CHAIN composition
# ---------------------------------------------------------------------------

# 3. chain composition (PV-11a: from the catalog)
# ---------------------------------------------------------------------------

class TestChainComposition:
    """PV-11a: the 6-step module CHAIN (two Groq, three OpenRouter, one Gemini step on
    retired keys) is gone. run() asks the catalog for the role's chain, once per call."""

    def test_the_real_chain_is_the_fast_slot_chain_with_every_catalog_model(self, fake_bus, mock_llm):
        mock_llm.set_json_response({"name": "m", "description": "d", "language": "python",
                                     "inputs": "i", "outputs": "o", "edge_cases": [], "constraints": []})
        prompt_writer_lean.run(task_text="do a thing")
        chain = mock_llm.mock.call_args.kwargs["chain"]
        assert chain == build_fallback_chain("prompt_writer_lean")
        assert slot_for_role("prompt_writer_lean") == "fast"
        assert chain[0]["model"] == "openai/gpt-oss-20b"
        assert sorted(step["model"] for step in chain) == sorted(spec["id"] for spec in MODELS.values())
        # more than one provider, so one provider outage cannot empty the chain
        assert len({step["provider"] for step in chain}) >= 2

    def test_no_step_names_a_retired_account(self, fake_bus, mock_llm):
        mock_llm.set_json_response({"name": "m", "description": "d", "language": "python",
                                     "inputs": "i", "outputs": "o", "edge_cases": [], "constraints": []})
        prompt_writer_lean.run(task_text="do a thing")
        chain = mock_llm.mock.call_args.kwargs["chain"]
        assert all(step["key_env"].startswith("PROD_") for step in chain)
        assert {step["provider"] for step in chain} <= {"groq", "gemini", "anthropic"}

    def test_there_are_no_module_level_chain_constants(self):
        for name in ("CHAIN", "OPENROUTER_MODEL", "OPENROUTER_KEYS"):
            assert not hasattr(prompt_writer_lean, name), name

    def test_run_prefers_the_dynamic_chain_for_its_own_role(self, fake_bus, mock_llm, monkeypatch):
        dynamic = [{"provider": "groq", "model": "m", "key_env": "PROD_GROQ_120B_KEY_1"}]
        roles_asked = []

        def _fake_build(role, *a, **k):
            roles_asked.append(role)
            return dynamic

        monkeypatch.setattr("eo.dynamic_chain.build_fallback_chain", _fake_build)
        mock_llm.set_json_response({"name": "m", "description": "d", "language": "python",
                                     "inputs": "i", "outputs": "o", "edge_cases": [], "constraints": []})
        prompt_writer_lean.run(task_text="do a thing")
        chain = mock_llm.mock.call_args.kwargs["chain"]
        assert chain == dynamic
        assert roles_asked == ["prompt_writer_lean"]


# ---------------------------------------------------------------------------
# 4. Conversation-memory prepend (Part 23)
# ---------------------------------------------------------------------------

class TestConversationContextPrepend:
    def test_no_session_id_sends_plain_task_prefix(self, fake_bus, mock_llm):
        mock_llm.set_json_response({"name": "m", "description": "d", "language": "python",
                                     "inputs": "i", "outputs": "o", "edge_cases": [], "constraints": []})
        prompt_writer_lean.run(task_text="reverse a string")
        user_content = mock_llm.mock.call_args.kwargs["user_content"]
        assert user_content == "Task: reverse a string"

    def test_conversation_context_is_prepended_when_present(self, monkeypatch, fake_bus, mock_llm):
        monkeypatch.setattr(
            "eo.conversation_memory.get_full_context",
            lambda session_id, *a, **k: "[user]: earlier turn",
        )
        mock_llm.set_json_response({"name": "m", "description": "d", "language": "python",
                                     "inputs": "i", "outputs": "o", "edge_cases": [], "constraints": []})
        prompt_writer_lean.run(task_text="reverse a string", session_id="sess-1")
        user_content = mock_llm.mock.call_args.kwargs["user_content"]
        assert user_content.startswith("Recent conversation:\n[user]: earlier turn")
        assert user_content.endswith("Task: reverse a string")

    def test_stored_tier1_task_text_is_unaffected_by_the_prepend(self, monkeypatch, fake_bus, mock_llm):
        monkeypatch.setattr(
            "eo.conversation_memory.get_full_context",
            lambda session_id, *a, **k: "some prior context",
        )
        mock_llm.set_json_response({"name": "m", "description": "d", "language": "python",
                                     "inputs": "i", "outputs": "o", "edge_cases": [], "constraints": []})
        prompt_writer_lean.run(task_text="reverse a string", session_id="sess-1")
        assert read(KEYS["tier1_task_text"]) == "reverse a string"


# ---------------------------------------------------------------------------
# 5. run() end to end
# ---------------------------------------------------------------------------

class TestRun:
    def test_returns_parsed_spec_and_writes_it_to_memory(self, fake_bus, mock_llm):
        spec = {"name": "reverse_string", "description": "reverses a string", "language": "python",
                "inputs": "a string", "outputs": "the reversed string", "edge_cases": ["empty string"],
                "constraints": []}
        mock_llm.set_response(f"```json\n{json.dumps(spec)}\n```")
        result = prompt_writer_lean.run(task_text="reverse a string")
        assert result == spec
        assert read(KEYS["tier1_module_spec"]) == spec

    def test_forwards_session_id_path_and_domain(self, fake_bus, mock_llm):
        mock_llm.set_json_response({"name": "m", "description": "d", "language": "python",
                                     "inputs": "i", "outputs": "o", "edge_cases": [], "constraints": []})
        prompt_writer_lean.run(task_text="x", session_id="sess-2", path="direct", domain="coding")
        kwargs = mock_llm.mock.call_args.kwargs
        assert kwargs["session_id"] == "sess-2"
        assert kwargs["path"] == "direct"
        assert kwargs["domain"] == "coding"
        assert kwargs["agent_name"] == "Prompt Writer (lean)"
