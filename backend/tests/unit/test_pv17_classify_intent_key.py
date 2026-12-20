"""
tests/unit/test_pv17_classify_intent_key.py: PV-17.

utils/llm_client.classify_tool_intent() takes its key from the groq-120b pool only.
The retired fallback (CLASSIFY_INTENT_KEY_ENV, a retired key variable name) is gone;
with no key configured the call fails open like every other failure of that function.
"""
import os

import pytest

from utils import llm_client

TOOLS = [{"type": "function", "function": {"name": "t", "description": "d",
                                            "parameters": {"type": "object", "properties": {}}}}]


@pytest.fixture
def no_groq_keys(monkeypatch):
    monkeypatch.delenv("MINIME_USE_DEV_KEYS", raising=False)
    monkeypatch.delenv("DEV_GROQ_API_KEY", raising=False)
    for name in list(os.environ):
        if name.startswith("PROD_GROQ_120B_KEY_"):
            monkeypatch.delenv(name, raising=False)


def test_the_retired_fallback_constant_is_gone():
    assert not hasattr(llm_client, "CLASSIFY_INTENT_KEY_ENV")


def test_no_pool_key_fails_open_without_building_a_client(no_groq_keys, monkeypatch):
    built = []
    monkeypatch.setattr(llm_client, "_get_groq", lambda *a, **k: built.append(a))
    result = llm_client.classify_tool_intent("hello", TOOLS)
    assert result == {"tool_calls": [], "ambiguous": False, "content": None, "error": "no groq-120b key configured"}
    assert built == []


def test_the_first_key_of_the_pool_is_the_one_used(no_groq_keys, monkeypatch):
    monkeypatch.setenv("PROD_GROQ_120B_KEY_1", "x")
    seen = []

    def fake_get_groq(key_env, *args, **kwargs):
        seen.append(key_env)
        return None

    monkeypatch.setattr(llm_client, "_get_groq", fake_get_groq)
    result = llm_client.classify_tool_intent("hello", TOOLS)
    assert seen == ["PROD_GROQ_120B_KEY_1"]
    assert result["error"] == "PROD_GROQ_120B_KEY_1 not set" and result["tool_calls"] == []
