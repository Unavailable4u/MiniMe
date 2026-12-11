"""
tests/manual/test_anthropic.py -- PV-02 (provider_consolidation_guide.md).

Hits the REAL Anthropic API with the free/dev key DEV_ANTHROPIC_API_KEY (the
variable name in eo/model_catalog.py's "anthropic" pool). Skipped when that
variable is unset. Not run in CI (see tests/manual/conftest.py).

What it proves that the unit tests cannot: that claude-haiku-5-5 really
accepts the request shape llm_client.py builds (output_config effort, no
temperature / top_p / top_k / prefill / thinking), that the reply's text
blocks are what the code reads, that usage and stop_reason have the shape the
mapping assumes, and that streaming works end to end.

It calls the Anthropic functions directly (no Redis, no Postgres), so it
needs nothing but the key. Each call asks for a tiny answer; a whole run
costs a fraction of a cent.

Run from backend/, with your venv active:

    DEV_ANTHROPIC_API_KEY=... python -m pytest tests/manual/test_anthropic.py -v -s

(or put the key in .env; this file calls load_dotenv()). Never paste a key
into a test file, a log or a chat.
"""
import os

import pytest
from dotenv import load_dotenv

load_dotenv()

pytestmark = [
    pytest.mark.manual,
    pytest.mark.skipif(not os.getenv("DEV_ANTHROPIC_API_KEY"),
                       reason="DEV_ANTHROPIC_API_KEY not set"),
]

from eo import model_catalog  # noqa: E402
from utils import llm_client  # noqa: E402

KEY_ENV = "DEV_ANTHROPIC_API_KEY"
MODEL = model_catalog.MODELS["haiku-5-5"]["id"]
SYSTEM = "You are a terse assistant."


@pytest.fixture(scope="module")
def client():
    built = llm_client._get_anthropic(KEY_ENV)
    assert built is not None
    assert built.max_retries == 0
    return built


def _budget(effort):
    """The same sizing the walker uses: step budget + thinking headroom."""
    return llm_client._anthropic_max_tokens_for(MODEL, {"max_tokens": 200, "effort": effort})


@pytest.mark.parametrize("effort", ["low", "medium", "high"])
def test_each_effort_level_is_accepted_and_returns_text(client, effort):
    text, usage, finish, headers = llm_client._call_anthropic_step(
        client, MODEL, SYSTEM, "Reply with the single word: pong",
        max_tokens=_budget(effort), effort=effort)
    print(f"[{effort}] text={text!r} finish={finish} usage={usage!r} "
          f"reasoning={usage.completion_tokens_details.reasoning_tokens}")
    assert "pong" in text.lower()
    assert finish == "stop"
    assert headers is None
    assert usage.prompt_tokens > 0
    assert usage.completion_tokens > 0
    assert usage.total_tokens == usage.prompt_tokens + usage.completion_tokens


def test_json_mode_returns_one_parseable_object(client):
    import json
    text, _usage, finish, _h = llm_client._call_anthropic_step(
        client, MODEL, SYSTEM, 'Give {"color": <a colour name>} for the sky on a clear day.',
        max_tokens=_budget("low"), effort="low", json_mode=True)
    print("json text:", text)
    # The model may wrap the object in a code fence; the unit-level contract is
    # "one JSON object and nothing else", so find it before parsing.
    start, end = text.find("{"), text.rfind("}")
    assert start != -1 and end > start
    parsed = json.loads(text[start:end + 1])
    assert "color" in parsed
    assert finish == "stop"


def test_a_too_small_budget_is_reported_as_length_or_an_empty_budget_error(client):
    """With max_tokens=1 nothing useful can come back. The code must not
    return an empty string as if it were an answer: it either returns partial
    text with finish_reason 'length' or raises _EmptyReasoningBudgetError."""
    try:
        text, _usage, finish, _h = llm_client._call_anthropic_step(
            client, MODEL, SYSTEM, "Write a long poem about the sea.",
            max_tokens=1, effort="low")
    except llm_client._EmptyReasoningBudgetError as exc:
        assert exc.finish_reason == "length"
        return
    assert finish == "length"


def test_streaming_yields_text_and_the_final_usage(client):
    pieces = []
    usage, finish = llm_client._stream_anthropic_step(
        client, MODEL, SYSTEM, "Count from 1 to 5, separated by commas.",
        _budget("low"), "low", False, pieces.append)
    full = "".join(pieces)
    print("stream:", repr(full), usage)
    assert "1" in full and "5" in full
    assert len(pieces) >= 1
    assert finish == "stop"
    assert usage.prompt_tokens > 0 and usage.completion_tokens > 0


def test_an_unknown_model_is_a_status_error_the_code_can_classify(client):
    """A 404 must come out as an SDK status error (so the chain walker's
    error handling sees it), never as an empty answer."""
    import anthropic

    from utils.llm_errors import classify_error
    with pytest.raises(anthropic.APIStatusError) as info:
        llm_client._call_anthropic_step(client, "claude-does-not-exist", SYSTEM, "hi",
                                        max_tokens=50, effort="low")
    assert info.value.status_code in (400, 404)
    print("classified as:", classify_error(info.value))


def test_a_bad_key_is_permanent_auth(monkeypatch):
    import anthropic

    from utils.llm_errors import ErrorBucket, classify_error
    monkeypatch.setattr(llm_client, "_client_cache", {})
    monkeypatch.setenv("DEV_ANTHROPIC_BAD_KEY", "sk-ant-invalid-for-test")
    bad = llm_client._get_anthropic("DEV_ANTHROPIC_BAD_KEY")
    with pytest.raises(anthropic.APIStatusError) as info:
        llm_client._call_anthropic_step(bad, MODEL, SYSTEM, "hi", max_tokens=50, effort="low")
    assert info.value.status_code == 401
    assert classify_error(info.value) == ErrorBucket.PERMANENT_AUTH
