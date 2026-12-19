"""Patch I01 -- unit tests for codeagent/hello.py (the walking skeleton's turn runner)."""
import asyncio
import logging
from pathlib import Path

import pytest

from codeagent import hello, run_handlers
from codeagent.model_adapter import Message
from codeagent.run_handlers import RunHandlers

SERVER = Path(__file__).resolve().parents[2] / "api" / "server.py"


# ---- configuration --------------------------------------------------------------------------

def test_no_provider_key_gives_an_empty_chain():
    assert hello.build_chain({}) == []


def test_every_provider_with_a_key_is_in_the_chain_in_the_catalogs_order():
    fake = "k" * 12
    env = {"PROD_GEMINI_KEY_1": fake, "PROD_GROQ_120B_KEY_1": fake, "PROD_ANTHROPIC_KEY_1": fake}
    chain = hello.build_chain(env)
    assert [(s["provider"], s["model"]) for s in chain] == [
        ("anthropic", "claude-haiku-5-5"), ("groq", "openai/gpt-oss-120b"), ("gemini", "gemini-3.1-flash-lite")]
    assert chain[1] == {"provider": "groq", "model": "openai/gpt-oss-120b", "pool": "groq-120b",
                        "key_env": "PROD_GROQ_120B_KEY_1"}
    assert fake not in repr(chain)                     # the chain names the variable, never its value


def test_the_small_groq_model_is_the_tail_of_the_chain():
    fake = "k" * 12
    env = {"PROD_GROQ_120B_KEY_1": fake, "PROD_GROQ_20B_KEY_1": fake}
    chain = hello.build_chain(env)
    assert [(s["pool"], s["model"]) for s in chain] == [
        ("groq-120b", "openai/gpt-oss-120b"), ("groq-20b", "openai/gpt-oss-20b")]


def test_a_numbered_key_is_found_and_the_lowest_number_is_the_hint():
    env = {"PROD_GROQ_120B_KEY_3": "k" * 12, "PROD_GROQ_120B_KEY_2": "k" * 12}
    (step,) = hello.build_chain(env)
    assert step["provider"] == "groq" and step["key_env"] == "PROD_GROQ_120B_KEY_2"


def test_a_blank_key_does_not_count():
    assert hello.build_chain({"PROD_ANTHROPIC_KEY_1": "   "}) == []


def test_the_retired_key_names_are_not_read():
    fake = "k" * 12
    env = {"GROQ_API_KEY": fake, "GROQ_API_KEY_3": fake, "MISTRAL_API_KEY": fake, "OPENROUTER_API_KEY": fake}
    assert hello.build_chain(env) == []


def test_the_model_can_be_named_by_environment_and_replaces_only_the_first_step():
    fake = "k" * 12
    env = {"PROD_ANTHROPIC_KEY_1": fake, "PROD_GROQ_120B_KEY_1": fake, "M2C_HELLO_MODEL": "some/model-1"}
    chain = hello.build_chain(env)
    assert chain[0]["model"] == "some/model-1" and chain[0]["provider"] == "anthropic"
    assert chain[1]["model"] == "openai/gpt-oss-120b"


# ---- message mapping ----------------------------------------------------------------------

def test_the_conversation_becomes_system_user_assistant_messages():
    items = [{"role": "user", "text": "a"}, {"role": "assistant", "text": "b"}, {"role": "user", "text": "c"}]
    msgs = hello._to_messages(items)
    assert [m.role for m in msgs] == ["system", "user", "assistant", "user"]
    assert msgs[0] == Message.system(hello.SYSTEM_PROMPT)


def test_items_that_are_not_text_are_skipped_not_guessed_at():
    items = [{"role": "user", "text": "a"}, {"role": "assistant", "text": ""}, {"role": "tool", "text": "x"},
             {"role": "assistant"}]
    assert [m.role for m in hello._to_messages(items)] == ["system", "user"]


# ---- installation -----------------------------------------------------------------------------

@pytest.fixture
def handlers(monkeypatch):
    from codeagent import emitter as emitter_module
    em = emitter_module.RunEmitter()
    monkeypatch.setattr(emitter_module, "_EMITTER", em)
    h = RunHandlers(emitter=em)
    monkeypatch.setattr(run_handlers, "_HANDLERS", h)
    return h


def test_install_wires_the_runner_and_three_hooks_and_is_safe_twice(handlers):
    hello.install()
    hello.install()
    assert handlers._turn_runner is hello.run_turn
    for name, fn in (("_on_cancel", hello._on_cancel), ("_on_resume", hello._on_resume),
                     ("_on_run_disconnect", hello._on_run_disconnect)):
        hooks = [h for h in getattr(handlers, name) if h is fn]
        assert len(hooks) == 1, f"{name} registered {len(hooks)} times"


def test_install_keeps_the_openai_sdk_from_logging_prompts(handlers):
    sdk = logging.getLogger("openai")
    before = sdk.level
    try:
        sdk.setLevel(logging.DEBUG)
        hello.install()
        assert sdk.getEffectiveLevel() >= logging.INFO
        sdk.setLevel(logging.ERROR)
        hello.install()
        assert sdk.level == logging.ERROR              # never lowered
    finally:
        sdk.setLevel(before)


def test_server_installs_the_wiring_not_hello_right_after_the_run_handlers():
    """Patch S15 replaced the line: hello.py is no longer installed by server.py. M2C_LOOP=hello (wiring.install) is the
    only way it is, tests/unit/test_codeagent_wiring.py::test_kill_switch_*."""
    text = SERVER.read_text(encoding="utf-8")
    lines = [ln for ln in text.splitlines() if ln.strip()]
    i = next(n for n, ln in enumerate(lines) if ln.startswith("codeagent_run_handlers.install()"))
    assert lines[i + 1].startswith("codeagent_wiring.install()")
    assert "from codeagent import wiring as codeagent_wiring" in text
    assert "codeagent_hello" not in text and "from codeagent import hello" not in text


def test_the_lock_registry_does_not_keep_locks_alive():
    import gc

    async def use():
        async with hello._turn_lock("run-x"):
            assert "run-x" in hello._LOCKS

    asyncio.run(use())
    gc.collect()
    assert "run-x" not in hello._LOCKS
