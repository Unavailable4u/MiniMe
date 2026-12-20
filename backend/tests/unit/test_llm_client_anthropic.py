"""
tests/unit/test_llm_client_anthropic.py -- PV-02 (provider_consolidation_guide.md,
section PV-02: the native Anthropic step in utils/llm_client.py).

What this pins, against the REAL utils/llm_client.py code (only the provider
client at the very edge is faked, same approach as
tests/integration/test_retry_policy_regression.py):

  1. Request shape: Haiku 5.5 rejects temperature / top_p / top_k / assistant
     prefill with HTTP 400, so none of them may ever be sent; `thinking` is not
     sent either (adaptive is the default); effort goes in
     output_config={"effort": ...}; json_mode adds one system line.
  2. Response shape: only blocks whose type is "text" are read.
  3. stop_reason -> finish_reason map, unknown reasons logged once.
  4. Usage: prompt = input + cache write + cache read; cache read is exposed
     as prompt_tokens_details.cached_tokens.
  5. Empty text + "length" -> one retry at 4x the budget, capped at the
     catalog's max_output_tokens.
  6. A real anthropic.RateLimitError flows through the existing error buckets
     (status code, Retry-After, RATE_LIMIT_WINDOW) and the PV-14 retry policy:
     another free key of the pool at once, else a short Retry-After waited out
     by the key balancer, a long one the next step. An auth or billing error
     takes the key out of rotation and moves on; a 5xx is retried after a
     1 s / 2 s backoff.
  7. _get_anthropic(): key through the catalog, max_retries=0, explicit
     timeout, None without a key.
  8. The streaming twin.
  9. Wire level: the REAL SDK client, with only the HTTP transport faked,
     sends a body without the forbidden fields and accepts a large
     non-streaming max_tokens (the SDK's own 10-minute guard never fires,
     because the client always has an explicit timeout).

Run standalone:
    python -m pytest tests/unit/test_llm_client_anthropic.py -v
"""
import asyncio
import inspect
import json
from datetime import date
from types import SimpleNamespace

import anthropic
import httpx2
import pytest

from eo import model_catalog
from tests.unit.pool_testkit import pool_harness
from utils import key_balancer as kb
from utils import llm_client
from utils.llm_client import ChainExhaustedError
from utils.llm_errors import ErrorBucket, classify_error

TODAY = date.today().isoformat()
HAIKU = "claude-haiku-5-5"
FORBIDDEN_KWARGS = ("temperature", "top_p", "top_k", "thinking")


# ---------------------------------------------------------------------------
# 0. Shared fakes.
# ---------------------------------------------------------------------------

def _usage(input_tokens=10, output_tokens=5, cache_write=0, cache_read=0, thinking=None):
    details = SimpleNamespace(thinking_tokens=thinking) if thinking is not None else None
    return SimpleNamespace(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_creation_input_tokens=cache_write,
        cache_read_input_tokens=cache_read,
        output_tokens_details=details,
    )


def _text_block(text):
    return SimpleNamespace(type="text", text=text)


def _message(text="hello", stop_reason="end_turn", usage=None, blocks=None):
    content = blocks if blocks is not None else ([_text_block(text)] if text is not None else [])
    return SimpleNamespace(content=content, stop_reason=stop_reason,
                           usage=usage if usage is not None else _usage())


def _rate_limit_error(retry_after="3", message="rate limited"):
    headers = {"retry-after": retry_after} if retry_after is not None else {}
    response = httpx2.Response(
        429, headers=headers,
        request=httpx2.Request("POST", "https://api.anthropic.com/v1/messages"))
    return anthropic.RateLimitError(message, response=response, body=None)


def _status_error(status, message="boom", body=None):
    response = httpx2.Response(
        status, request=httpx2.Request("POST", "https://api.anthropic.com/v1/messages"))
    return anthropic.APIStatusError(message, response=response, body=body)


class _FakeStream:
    """What `client.messages.stream(...)` returns: a context manager with
    .text_stream and .get_final_message(), like anthropic's MessageStream."""

    def __init__(self, deltas, final, raise_after=None):
        self._deltas = deltas
        self._final = final
        self._raise_after = raise_after
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.closed = True
        return False

    @property
    def text_stream(self):
        def _gen():
            yield from self._deltas
            if self._raise_after is not None:
                raise self._raise_after
        return _gen()

    def get_final_message(self):
        return self._final


class _FakeAnthropicClient:
    """Fake for the two calls this module makes: messages.create(**kw) and
    messages.stream(**kw). `script` / `stream_script` hold one item per call:
    an exception (raised), a message (create) or a _FakeStream (stream)."""

    def __init__(self, script=None, stream_script=None):
        self._script = list(script or [])
        self._stream_script = list(stream_script or [])
        self.create_calls = []
        self.stream_calls = []
        outer = self

        class _Messages:
            @staticmethod
            def create(**kwargs):
                outer.create_calls.append(kwargs)
                if not outer._script:
                    raise AssertionError(
                        f"fake client ran out of scripted create() results on call "
                        f"#{len(outer.create_calls)} -- the code made more calls than scripted")
                item = outer._script.pop(0)
                if isinstance(item, BaseException):
                    raise item
                return item

            @staticmethod
            def stream(**kwargs):
                outer.stream_calls.append(kwargs)
                if not outer._stream_script:
                    raise AssertionError("fake client ran out of scripted stream() results")
                item = outer._stream_script.pop(0)
                if isinstance(item, BaseException):
                    raise item
                return item

        self.messages = _Messages()

    @property
    def call_count(self):
        return len(self.create_calls) + len(self.stream_calls)


class _FakeEmitter:
    def __init__(self):
        self.calls = []

    def __call__(self, event_type, session_id=None, agent=None, tier=None, payload=None):
        self.calls.append({"event_type": event_type, "payload": payload})
        return True


@pytest.fixture
def harness(monkeypatch):
    """Fake bus / emitter, a key balancer on a fake clock (PV-14), the 5xx
    backoff sleep replaced by a recorder, plus make_client() to register a
    scripted fake for an Anthropic key variable (it also sets the variable, so
    the key joins the anthropic pool). Key variables must be named
    PROD_ANTHROPIC_KEY_<digits>, as the pool reads them."""
    base = pool_harness(monkeypatch, pools=())
    monkeypatch.setattr(llm_client, "emit_event", _FakeEmitter())

    clients = {}
    getter_calls = []

    def make_client(key_env, script=None, stream_script=None):
        monkeypatch.setenv(key_env, "test-value")
        clients[key_env] = _FakeAnthropicClient(script, stream_script)
        return clients[key_env]

    def _get_anthropic(key_env, timeout=None):
        getter_calls.append((key_env, timeout))
        return clients.get(key_env)

    monkeypatch.setattr(llm_client, "_get_anthropic", _get_anthropic)
    yield {"bus": base.bus, "sleep_calls": base.sleeps, "clock": base.clock,
           "balancer": base.balancer, "make_client": make_client,
           "getter_calls": getter_calls}
    kb.reset_balancer()


def _key_state(harness, name):
    """The balancer's view of one key of the anthropic pool."""
    return harness["balancer"].snapshot()["pools"]["anthropic"]["keys"][name]


def _step(key_env="PROD_ANTHROPIC_KEY_1", **extra):
    step = {"provider": "anthropic", "model": HAIKU, "key_env": key_env}
    step.update(extra)
    return step


def _generate(chain, **kwargs):
    return llm_client.generate_text("system prompt", "user content", chain,
                                    agent_name="PV-02 Test Agent", **kwargs)


def _collect_stream(chain):
    async def _run():
        out = []
        async for chunk in llm_client.stream_completion(
                "system prompt", "user content", chain, agent_name="PV-02 Test Agent"):
            out.append(chunk)
        return out
    return asyncio.run(_run())


# ---------------------------------------------------------------------------
# 1. Request shape (_anthropic_request_kwargs and the blocking call).
# ---------------------------------------------------------------------------

def test_request_has_none_of_the_forbidden_parameters():
    client = _FakeAnthropicClient([_message("ok")])
    llm_client._call_anthropic_step(client, HAIKU, "sys", "user", max_tokens=100)
    kwargs = client.create_calls[0]
    for name in FORBIDDEN_KWARGS:
        assert name not in kwargs, f"{name} must never be sent to Haiku 5.5"
    # No assistant-message prefill: every message is a user message.
    assert [m["role"] for m in kwargs["messages"]] == ["user"]


def test_request_shape_for_a_plain_call():
    client = _FakeAnthropicClient([_message("ok")])
    llm_client._call_anthropic_step(client, HAIKU, "the system prompt", "the user text",
                                    max_tokens=321, effort="high")
    kwargs = client.create_calls[0]
    assert kwargs == {
        "model": HAIKU,
        "max_tokens": 321,
        "messages": [{"role": "user", "content": "the user text"}],
        "output_config": {"effort": "high"},
        "system": "the system prompt",
    }


def test_request_omits_system_when_there_is_none():
    kwargs = llm_client._anthropic_request_kwargs(HAIKU, "", "u", 10, "low", json_mode=False)
    assert "system" not in kwargs


def test_max_tokens_falls_back_to_the_default_when_none():
    kwargs = llm_client._anthropic_request_kwargs(HAIKU, "s", "u", None, "low", json_mode=False)
    assert kwargs["max_tokens"] == llm_client.DEFAULT_MAX_TOKENS


def test_effort_defaults_to_medium():
    client = _FakeAnthropicClient([_message("ok")])
    llm_client._call_anthropic_step(client, HAIKU, "s", "u", max_tokens=50)
    assert client.create_calls[0]["output_config"] == {"effort": "medium"}


@pytest.mark.parametrize("step, expected", [
    ({"effort": "low"}, "low"),
    ({"effort": "medium"}, "medium"),
    ({"effort": "high"}, "high"),
    ({}, "medium"),
    (None, "medium"),
    ({"effort": "min"}, "medium"),       # abstract levels are not Anthropic values
    ({"effort": "extreme"}, "medium"),
    ({"effort": None}, "medium"),
    ({"effort": 3}, "medium"),
])
def test_effort_for_step(step, expected):
    assert llm_client._anthropic_effort(step) == expected


def test_an_invalid_effort_never_reaches_the_request():
    kwargs = llm_client._anthropic_request_kwargs(HAIKU, "s", "u", 10, "extreme", json_mode=False)
    assert kwargs["output_config"] == {"effort": "medium"}


def test_json_mode_adds_a_system_line_after_the_existing_system_prompt():
    kwargs = llm_client._anthropic_request_kwargs(HAIKU, "You are X.", "u", 10, "low", json_mode=True)
    assert kwargs["system"] == "You are X.\n\nRespond with one JSON object and nothing else."


def test_json_mode_with_no_system_prompt_is_just_the_line():
    kwargs = llm_client._anthropic_request_kwargs(HAIKU, "", "u", 10, "low", json_mode=True)
    assert kwargs["system"] == "Respond with one JSON object and nothing else."


def test_json_mode_sends_no_response_format_and_no_prefill():
    kwargs = llm_client._anthropic_request_kwargs(HAIKU, "s", "u", 10, "low", json_mode=True)
    assert "response_format" not in kwargs
    assert [m["role"] for m in kwargs["messages"]] == ["user"]


def test_request_kwargs_are_all_real_sdk_parameters():
    """A typo in a kwarg name would only show up as a TypeError in production.
    Check every key against the installed SDK's own signatures, for both the
    blocking and the streaming call."""
    kwargs = llm_client._anthropic_request_kwargs(HAIKU, "s", "u", 10, "high", json_mode=True)
    from anthropic.resources.messages import Messages
    for method in (Messages.create, Messages.stream):
        params = inspect.signature(method).parameters
        for key in kwargs:
            assert key in params, f"{key} is not a parameter of Messages.{method.__name__}"
    # And the SDK itself no longer has the parameters Haiku 5.5 rejects.
    assert "temperature" not in inspect.signature(Messages.create).parameters


# ---------------------------------------------------------------------------
# 2. Response shape: only "text" blocks.
# ---------------------------------------------------------------------------

def test_only_text_blocks_are_returned():
    blocks = [
        SimpleNamespace(type="thinking", thinking="secret reasoning", signature="s"),
        _text_block("Hello, "),
        SimpleNamespace(type="redacted_thinking", data="xx"),
        SimpleNamespace(type="tool_use", id="t1", name="f", input={}),
        _text_block("world"),
    ]
    client = _FakeAnthropicClient([_message(blocks=blocks)])
    text, _usage_obj, finish, headers = llm_client._call_anthropic_step(client, HAIKU, "s", "u", max_tokens=50)
    assert text == "Hello, world"
    assert "secret reasoning" not in text
    assert finish == "stop"
    assert headers is None


def test_thinking_only_reply_is_empty_text():
    blocks = [SimpleNamespace(type="thinking", thinking="long thoughts", signature="s")]
    assert llm_client._anthropic_text(_message(blocks=blocks)) == ""


def test_text_is_stripped():
    assert llm_client._anthropic_text(_message("  padded \n")) == "padded"


def test_a_message_with_no_content_is_empty_text():
    assert llm_client._anthropic_text(SimpleNamespace(content=None)) == ""
    assert llm_client._anthropic_text(_message(blocks=[])) == ""


# ---------------------------------------------------------------------------
# 3. stop_reason -> finish_reason.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("stop_reason, expected", [
    ("end_turn", "stop"),
    ("stop_sequence", "stop"),
    ("max_tokens", "length"),
    ("tool_use", "tool_calls"),
])
def test_stop_reason_map(stop_reason, expected):
    assert llm_client._anthropic_finish_reason(stop_reason) == expected


def test_unknown_stop_reason_becomes_stop_and_is_logged_once(monkeypatch, capsys):
    monkeypatch.setattr(llm_client, "_anthropic_unknown_stop_reasons_logged", set())
    assert llm_client._anthropic_finish_reason("refusal") == "stop"
    assert llm_client._anthropic_finish_reason("refusal") == "stop"
    assert llm_client._anthropic_finish_reason("refusal") == "stop"
    out = capsys.readouterr().out
    assert out.count("'refusal'") == 1
    # A different unknown reason is logged on its own, once.
    llm_client._anthropic_finish_reason("pause_turn")
    llm_client._anthropic_finish_reason("pause_turn")
    out = capsys.readouterr().out
    assert out.count("'pause_turn'") == 1


def test_none_stop_reason_is_treated_as_stop(monkeypatch):
    monkeypatch.setattr(llm_client, "_anthropic_unknown_stop_reasons_logged", set())
    assert llm_client._anthropic_finish_reason(None) == "stop"


def test_every_documented_sdk_stop_reason_has_a_deliberate_outcome():
    """If a new SDK adds a stop_reason, this lists what the map does not know
    about, so the omission is a decision and not an accident."""
    from typing import get_args
    from anthropic.types import StopReason
    mapped = set(llm_client._ANTHROPIC_STOP_REASON_MAP)
    unmapped = set(get_args(StopReason)) - mapped
    assert unmapped == {"pause_turn", "refusal", "model_context_window_exceeded"}


# ---------------------------------------------------------------------------
# 4. Usage mapping.
# ---------------------------------------------------------------------------

def test_usage_without_cache():
    usage = llm_client._AnthropicUsage(_usage(input_tokens=100, output_tokens=40))
    assert usage.prompt_tokens == 100
    assert usage.completion_tokens == 40
    assert usage.total_tokens == 140
    assert usage.prompt_tokens_details.cached_tokens == 0


def test_usage_prompt_total_includes_cache_writes_and_reads():
    usage = llm_client._AnthropicUsage(
        _usage(input_tokens=10, output_tokens=5, cache_write=300, cache_read=7000))
    assert usage.prompt_tokens == 10 + 300 + 7000
    assert usage.prompt_tokens_details.cached_tokens == 7000   # reads only
    assert usage.completion_tokens == 5
    assert usage.total_tokens == 10 + 300 + 7000 + 5
    assert usage.input_tokens == 10
    assert usage.cache_creation_input_tokens == 300
    assert usage.cache_read_input_tokens == 7000


def test_usage_exposes_thinking_tokens_as_reasoning_tokens():
    usage = llm_client._AnthropicUsage(_usage(output_tokens=900, thinking=850))
    assert usage.completion_tokens == 900            # thinking is already inside it
    assert usage.completion_tokens_details.reasoning_tokens == 850


def test_usage_without_thinking_details_has_none_reasoning_tokens():
    usage = llm_client._AnthropicUsage(_usage())
    assert usage.completion_tokens_details.reasoning_tokens is None


@pytest.mark.parametrize("raw", [None, SimpleNamespace(), SimpleNamespace(
    input_tokens=None, output_tokens=None,
    cache_creation_input_tokens=None, cache_read_input_tokens=None)])
def test_usage_tolerates_missing_or_none_fields(raw):
    usage = llm_client._AnthropicUsage(raw)
    assert usage.prompt_tokens == 0
    assert usage.total_tokens == 0
    assert usage.prompt_tokens_details.cached_tokens == 0


def test_usage_ignores_booleans_and_strings():
    usage = llm_client._AnthropicUsage(SimpleNamespace(
        input_tokens=True, output_tokens="12",
        cache_creation_input_tokens=None, cache_read_input_tokens=None))
    assert usage.input_tokens == 0
    assert usage.output_tokens == 0


def test_usage_reads_the_shape_the_rest_of_the_module_expects():
    usage = llm_client._AnthropicUsage(_usage(input_tokens=20, output_tokens=30, cache_read=50))
    assert llm_client._extract_total_tokens(usage) == 100
    assert llm_client._usage_details_from_usage(usage) == {"input": 70, "output": 30, "total": 100}
    assert "cache_read=50" in repr(usage)


# ---------------------------------------------------------------------------
# 5. Empty text after thinking -> one retry at 4x.
# ---------------------------------------------------------------------------

def test_empty_text_with_length_raises_the_budget_error():
    client = _FakeAnthropicClient([_message(text=None, stop_reason="max_tokens",
                                            usage=_usage(output_tokens=999, thinking=999))])
    with pytest.raises(llm_client._EmptyReasoningBudgetError) as info:
        llm_client._call_anthropic_step(client, HAIKU, "s", "u", max_tokens=999)
    assert info.value.finish_reason == "length"
    assert info.value.model == HAIKU


def test_empty_text_with_a_normal_stop_is_returned_not_raised():
    client = _FakeAnthropicClient([_message(text=None, stop_reason="end_turn")])
    text, _u, finish, _h = llm_client._call_anthropic_step(client, HAIKU, "s", "u", max_tokens=50)
    assert (text, finish) == ("", "stop")


def test_text_with_length_is_returned_for_the_continuation_logic():
    client = _FakeAnthropicClient([_message("partial answer", stop_reason="max_tokens")])
    text, _u, finish, _h = llm_client._call_anthropic_step(client, HAIKU, "s", "u", max_tokens=50)
    assert (text, finish) == ("partial answer", "length")


def test_empty_text_retries_once_at_four_times_the_budget(harness):
    client = harness["make_client"]("PROD_ANTHROPIC_KEY_1", script=[
        _message(text=None, stop_reason="max_tokens", usage=_usage(output_tokens=100)),
        _message("recovered", stop_reason="end_turn"),
    ])
    result = _generate([_step(max_tokens=1000, effort="medium")])   # PV-08: a bare step now follows the run mode
    assert result == "recovered"
    assert client.call_count == 2
    first, second = client.create_calls
    # medium effort adds 2048 of thinking headroom to the explicit 1000.
    assert first["max_tokens"] == 1000 + 2048
    assert second["max_tokens"] == (1000 + 2048) * 4


def test_the_retry_budget_is_capped_at_the_catalog_maximum(harness):
    cap = model_catalog.MODELS["haiku-5-5"]["max_output_tokens"]
    big = 50_000
    client = harness["make_client"]("PROD_ANTHROPIC_KEY_1", script=[
        _message(text=None, stop_reason="max_tokens"),
        _message("recovered"),
    ])
    assert _generate([_step(max_tokens=big, effort="medium")]) == "recovered"   # PV-08: explicit, not the mode's
    assert client.create_calls[0]["max_tokens"] == big + 2048
    assert client.create_calls[1]["max_tokens"] == cap     # 4x would be 208,192


def test_the_retry_keeps_effort_and_json_mode(harness):
    client = harness["make_client"]("PROD_ANTHROPIC_KEY_1", script=[
        _message(text=None, stop_reason="max_tokens"),
        _message('{"a": 1}'),
    ])
    _generate([_step(max_tokens=500, effort="high", json_mode=True)])
    for kwargs in client.create_calls:
        assert kwargs["output_config"] == {"effort": "high"}
        assert kwargs["system"].endswith("Respond with one JSON object and nothing else.")
        for name in FORBIDDEN_KWARGS:
            assert name not in kwargs


# ---------------------------------------------------------------------------
# 6. Through generate_text(): success, usage, errors.
# ---------------------------------------------------------------------------

def test_success_path_logs_usage_tagged_anthropic(harness):
    harness["make_client"]("PROD_ANTHROPIC_KEY_1", script=[
        _message("answer", usage=_usage(input_tokens=10, output_tokens=5,
                                        cache_write=100, cache_read=400)),
    ])
    assert _generate([_step()]) == "answer"
    record = harness["bus"].store[f"usage:anthropic:PROD_ANTHROPIC_KEY_1:{TODAY}"]
    assert record["requests"] == 1
    assert record["tokens"] == 10 + 100 + 400 + 5
    assert record["model"] == HAIKU


def test_the_step_model_and_default_budget_reach_the_request(harness):
    client = harness["make_client"]("PROD_ANTHROPIC_KEY_1", script=[_message("ok")])
    _generate([_step(effort="medium")])   # PV-08: a bare step now follows the run mode (tests/unit/test_effort.py)
    kwargs = client.create_calls[0]
    assert kwargs["model"] == HAIKU
    # No explicit max_tokens: DEFAULT_MAX_TOKENS plus medium headroom.
    assert kwargs["max_tokens"] == llm_client.DEFAULT_MAX_TOKENS + 2048
    assert kwargs["output_config"] == {"effort": "medium"}


def test_step_effort_and_timeout_reach_the_client_call(harness):
    client = harness["make_client"]("PROD_ANTHROPIC_KEY_1", script=[_message("ok")])
    _generate([_step(effort="low", timeout=42)])
    assert client.create_calls[0]["output_config"] == {"effort": "low"}
    assert harness["getter_calls"] == [("PROD_ANTHROPIC_KEY_1", 42)]


def test_a_pool_with_no_key_is_skipped(harness):
    # No key of the anthropic pool is configured: the step is skipped without
    # a client being asked for, and a chain left with nothing ends exhausted.
    with pytest.raises(ChainExhaustedError):
        _generate([_step("PROD_ANTHROPIC_KEY_MISSING")])
    assert harness["getter_calls"] == []


def test_the_step_key_is_only_a_hint_the_pool_decides_which_key_serves(harness):
    # The hint names a key that is not in the pool; the pool's own key is used,
    # and usage is booked under that key's name.
    client = harness["make_client"]("PROD_ANTHROPIC_KEY_2", script=[_message("from the pool")])
    assert _generate([_step("PROD_ANTHROPIC_KEY_MISSING")]) == "from the pool"
    assert client.call_count == 1
    assert f"usage:anthropic:PROD_ANTHROPIC_KEY_2:{TODAY}" in harness["bus"].store


def test_a_real_rate_limit_error_is_classified_like_the_other_providers():
    exc = _rate_limit_error(retry_after="3")
    assert isinstance(exc, llm_client._TRANSIENT_SDK_ERRORS)
    assert isinstance(exc, llm_client._TRANSIENT_ERRORS)
    assert llm_client._status_code_from_exc(exc) == 429
    assert llm_client._retry_after_seconds(exc) == 3
    assert classify_error(exc) == ErrorBucket.RATE_LIMIT_WINDOW


def test_overloaded_529_is_transient_network():
    exc = _status_error(529, "Overloaded", body={"type": "error", "error": {"type": "overloaded_error"}})
    assert isinstance(exc, llm_client._TRANSIENT_ERRORS)
    assert llm_client._status_code_from_exc(exc) == 529
    assert classify_error(exc) == ErrorBucket.TRANSIENT_NETWORK


@pytest.mark.parametrize("status, bucket", [
    (400, ErrorBucket.MALFORMED_REQUEST),
    (401, ErrorBucket.PERMANENT_AUTH),
    (403, ErrorBucket.PERMANENT_AUTH),
    (500, ErrorBucket.TRANSIENT_NETWORK),
    (503, ErrorBucket.TRANSIENT_NETWORK),
])
def test_anthropic_status_errors_land_in_the_existing_buckets(status, bucket):
    assert classify_error(_status_error(status)) == bucket


def test_a_rate_limit_hops_to_another_free_key_at_once(harness):
    """PV-14: a 429 with another free key in the pool is retried on that key
    straight away, with no wait. The balancer holds the limited key out for the
    provider's Retry-After; a 429 says nothing about the key's health."""
    first = harness["make_client"]("PROD_ANTHROPIC_KEY_1", script=[_rate_limit_error("3")])
    second = harness["make_client"]("PROD_ANTHROPIC_KEY_2", script=[_message("from second key")])

    assert _generate([_step("PROD_ANTHROPIC_KEY_1"), _step("PROD_ANTHROPIC_KEY_2")]) == "from second key"

    assert first.call_count == 1 and second.call_count == 1
    assert harness["sleep_calls"] == [] and harness["clock"].waits == []
    assert _key_state(harness, "PROD_ANTHROPIC_KEY_1")["blocked"] is True
    assert _key_state(harness, "PROD_ANTHROPIC_KEY_1")["unhealthy"] is False
    assert _key_state(harness, "PROD_ANTHROPIC_KEY_2")["blocked"] is False


def test_a_short_retry_after_on_the_only_key_is_waited_out_by_the_balancer(harness):
    client = harness["make_client"]("PROD_ANTHROPIC_KEY_1", script=[
        _rate_limit_error("3"), _message("after the wait")])

    assert _generate([_step("PROD_ANTHROPIC_KEY_1")]) == "after the wait"

    assert client.call_count == 2
    assert sum(harness["clock"].waits) >= 3.0       # the provider's Retry-After, on the fake clock
    assert harness["sleep_calls"] == []             # the wait was the balancer's, not a sleep


def test_a_long_retry_after_on_the_only_key_moves_on_without_waiting(harness):
    client = harness["make_client"]("PROD_ANTHROPIC_KEY_1", script=[_rate_limit_error("600")])

    with pytest.raises(ChainExhaustedError):
        _generate([_step("PROD_ANTHROPIC_KEY_1")])

    assert client.call_count == 1
    assert harness["sleep_calls"] == [] and harness["clock"].waits == []


def test_an_auth_error_takes_the_key_out_of_rotation_and_hops_to_the_next_key(harness):
    first = harness["make_client"]("PROD_ANTHROPIC_KEY_1", script=[_status_error(401, "invalid x-api-key")])
    second = harness["make_client"]("PROD_ANTHROPIC_KEY_2", script=[_message("fallback")])

    assert _generate([_step("PROD_ANTHROPIC_KEY_1"), _step("PROD_ANTHROPIC_KEY_2")]) == "fallback"

    assert first.call_count == 1 and second.call_count == 1
    assert _key_state(harness, "PROD_ANTHROPIC_KEY_1")["unhealthy"] is True
    assert _key_state(harness, "PROD_ANTHROPIC_KEY_2")["unhealthy"] is False


def test_a_depleted_balance_takes_the_key_out_of_rotation_and_moves_on(harness):
    """Anthropic reports a depleted credit balance as an HTTP 400. It must be
    read as a billing failure (key unhealthy, next key), not as a malformed
    request, which would be raised to the caller."""
    body = {"type": "error", "error": {"type": "invalid_request_error", "message":
            "Your credit balance is too low to access the Anthropic API. "
            "Please go to Plans & Billing to upgrade or purchase credits."}}
    first = harness["make_client"]("PROD_ANTHROPIC_KEY_1", script=[
        _status_error(400, "Your credit balance is too low to access the Anthropic API.", body=body)])
    second = harness["make_client"]("PROD_ANTHROPIC_KEY_2", script=[_message("on the funded key")])

    assert _generate([_step("PROD_ANTHROPIC_KEY_1")]) == "on the funded key"

    assert first.call_count == 1 and second.call_count == 1
    assert _key_state(harness, "PROD_ANTHROPIC_KEY_1")["unhealthy"] is True


def test_a_server_error_is_retried_after_a_backoff_and_the_key_stays_healthy(harness):
    client = harness["make_client"]("PROD_ANTHROPIC_KEY_1", script=[
        _status_error(529, "Overloaded"), _message("recovered")])

    assert _generate([_step("PROD_ANTHROPIC_KEY_1")]) == "recovered"

    assert client.call_count == 2
    assert harness["sleep_calls"] == [1.0]          # the first backoff; jitter is off in the harness
    assert _key_state(harness, "PROD_ANTHROPIC_KEY_1")["unhealthy"] is False
    assert _key_state(harness, "PROD_ANTHROPIC_KEY_1")["in_flight"] == 0


def test_a_bad_request_raises_and_does_not_fall_through(harness):
    first = harness["make_client"]("PROD_ANTHROPIC_KEY_1", script=[_status_error(400, "invalid_request_error")])
    second = harness["make_client"]("PROD_ANTHROPIC_KEY_2", script=[_message("never reached")])
    with pytest.raises(anthropic.APIStatusError):
        _generate([_step("PROD_ANTHROPIC_KEY_1"), _step("PROD_ANTHROPIC_KEY_2")])
    assert first.call_count == 1
    assert second.call_count == 0
    assert _key_state(harness, "PROD_ANTHROPIC_KEY_1")["unhealthy"] is False


def test_a_length_stop_with_text_hands_the_partial_to_the_next_step(harness):
    """finish_reason "length" must reach _handle_finish_reason(), so Fix C's
    continuation (hand the partial text to the next chain step) works for an
    Anthropic step exactly like for the other providers."""
    first = harness["make_client"]("PROD_ANTHROPIC_KEY_1", script=[
        _message("first half ", stop_reason="max_tokens"),
    ])
    second = harness["make_client"]("PROD_ANTHROPIC_KEY_2", script=[
        _message("second half", stop_reason="end_turn"),
    ])
    result = _generate([_step("PROD_ANTHROPIC_KEY_1", max_tokens=100),
                        _step("PROD_ANTHROPIC_KEY_2", max_tokens=100)])
    assert "first half" in result and "second half" in result
    assert first.call_count == 1 and second.call_count == 1
    # The second call carries the continuation prompt, still a user message only.
    assert [m["role"] for m in second.create_calls[0]["messages"]] == ["user"]
    assert "first half" in second.create_calls[0]["messages"][0]["content"]


def test_a_length_stop_on_the_last_step_returns_the_partial_text(harness):
    harness["make_client"]("PROD_ANTHROPIC_KEY_1", script=[
        _message("only half", stop_reason="max_tokens"),
    ])
    assert _generate([_step(max_tokens=100)]) == "only half"


def test_an_anthropic_step_does_not_use_the_openai_shaped_path(harness, monkeypatch):
    def _boom(*a, **k):
        raise AssertionError("_call_step() must not be used for an anthropic step")
    monkeypatch.setattr(llm_client, "_call_step", _boom)
    harness["make_client"]("PROD_ANTHROPIC_KEY_1", script=[_message("ok")])
    assert _generate([_step()]) == "ok"


# ---------------------------------------------------------------------------
# 7. _get_anthropic().
# ---------------------------------------------------------------------------

@pytest.fixture
def clean_clients(monkeypatch):
    monkeypatch.setattr(llm_client, "_client_cache", {})


def test_get_anthropic_returns_none_without_a_key(monkeypatch, clean_clients):
    monkeypatch.delenv("PROD_ANTHROPIC_KEY_X", raising=False)
    assert llm_client._get_anthropic("PROD_ANTHROPIC_KEY_X") is None


def test_get_anthropic_returns_none_for_a_blank_key(monkeypatch, clean_clients):
    monkeypatch.setenv("PROD_ANTHROPIC_KEY_X", "   ")
    assert llm_client._get_anthropic("PROD_ANTHROPIC_KEY_X") is None


def test_get_anthropic_builds_a_client_with_no_sdk_retries_and_an_explicit_timeout(monkeypatch, clean_clients):
    monkeypatch.setenv("PROD_ANTHROPIC_KEY_X", "sk-test-value")
    client = llm_client._get_anthropic("PROD_ANTHROPIC_KEY_X")
    assert isinstance(client, anthropic.Anthropic)
    assert client.max_retries == 0
    assert client.timeout == llm_client._ANTHROPIC_DEFAULT_TIMEOUT_S == 180.0
    assert client.api_key == "sk-test-value"


def test_get_anthropic_honours_a_step_timeout(monkeypatch, clean_clients):
    monkeypatch.setenv("PROD_ANTHROPIC_KEY_X", "sk-test-value")
    client = llm_client._get_anthropic("PROD_ANTHROPIC_KEY_X", 45)
    assert client.timeout == 45
    assert client.max_retries == 0


def test_get_anthropic_caches_per_key_and_timeout(monkeypatch, clean_clients):
    monkeypatch.setenv("PROD_ANTHROPIC_KEY_X", "sk-a")
    monkeypatch.setenv("PROD_ANTHROPIC_KEY_Y", "sk-b")
    a1 = llm_client._get_anthropic("PROD_ANTHROPIC_KEY_X")
    a2 = llm_client._get_anthropic("PROD_ANTHROPIC_KEY_X")
    b = llm_client._get_anthropic("PROD_ANTHROPIC_KEY_Y")
    a_slow = llm_client._get_anthropic("PROD_ANTHROPIC_KEY_X", 300)
    assert a1 is a2
    assert a1 is not b and a1 is not a_slow


def test_get_anthropic_reads_the_key_through_the_catalog(monkeypatch, clean_clients):
    seen = []
    monkeypatch.setattr(llm_client._model_catalog, "api_key",
                        lambda name: seen.append(name) or "sk-from-catalog")
    client = llm_client._get_anthropic("DEV_ANTHROPIC_API_KEY")
    assert seen == ["DEV_ANTHROPIC_API_KEY"]
    assert client.api_key == "sk-from-catalog"


def test_the_real_getter_is_registered_for_both_walkers():
    source_walk = inspect.getsource(llm_client._walk_chain_once)
    source_stream = inspect.getsource(llm_client._walk_chain_once_stream)
    assert '"anthropic": _get_anthropic' in source_walk
    # The stream walker resolves its client through _client_for(), which holds
    # the registration (PV-14 moved it out of the walker's own source).
    assert "_client_for(" in source_stream
    assert '"anthropic": _get_anthropic' in inspect.getsource(llm_client._client_for)


# ---------------------------------------------------------------------------
# 8. max_tokens sizing.
# ---------------------------------------------------------------------------

CAP = model_catalog.MODELS["haiku-5-5"]["max_output_tokens"]


@pytest.mark.parametrize("step, expected", [
    ({"effort": "low"}, llm_client.DEFAULT_MAX_TOKENS + 0),
    ({"effort": "medium"}, llm_client.DEFAULT_MAX_TOKENS + 2048),
    ({"effort": "high"}, llm_client.DEFAULT_MAX_TOKENS + 6144),
    ({}, llm_client.DEFAULT_MAX_TOKENS + 2048),          # effort defaults to medium
    ({"max_tokens": 1000, "effort": "high"}, 1000 + 6144),
    ({"max_tokens": 1000}, 1000 + 2048),
    ({"max_tokens": 1000, "effort": "low"}, 1000),
])
def test_max_tokens_for_anthropic_adds_thinking_headroom(step, expected):
    assert llm_client._max_tokens_for("anthropic", HAIKU, step) == expected


def test_max_tokens_for_anthropic_is_capped_at_the_catalog_maximum():
    assert llm_client._max_tokens_for("anthropic", HAIKU, {"max_tokens": 10_000_000}) == CAP
    assert llm_client._max_tokens_for("anthropic", HAIKU, {"max_tokens": CAP - 1, "effort": "high"}) == CAP


def test_the_catalog_maximum_is_a_ceiling_not_the_default():
    assert llm_client._max_tokens_for("anthropic", HAIKU, {}) < CAP


def test_an_unknown_anthropic_model_has_no_ceiling():
    assert llm_client._catalog_max_output_tokens("anthropic", "claude-not-in-catalog") is None
    assert llm_client._max_tokens_for("anthropic", "claude-not-in-catalog",
                                      {"max_tokens": 500_000, "effort": "low"}) == 500_000


def test_catalog_max_lookup_is_by_provider_and_model_id():
    assert llm_client._catalog_max_output_tokens("anthropic", HAIKU) == CAP
    assert llm_client._catalog_max_output_tokens("groq", HAIKU) is None
    assert llm_client._catalog_max_output_tokens("groq", "openai/gpt-oss-120b") == 65_536


def test_other_providers_are_unchanged_by_the_anthropic_branch():
    explicit = {"max_tokens": 777}
    assert llm_client._max_tokens_for("groq", "openai/gpt-oss-120b", explicit) == 777


# ---------------------------------------------------------------------------
# 9. Streaming.
# ---------------------------------------------------------------------------

def test_stream_step_calls_on_text_per_delta_and_returns_usage_and_finish():
    final = _message("Hello world", usage=_usage(input_tokens=7, output_tokens=3, cache_read=11))
    stream = _FakeStream(["Hello", "", " world"], final)
    client = _FakeAnthropicClient(stream_script=[stream])
    got = []
    usage, finish = llm_client._stream_anthropic_step(
        client, HAIKU, "sys", "user", 200, "high", False, got.append)
    assert got == ["Hello", " world"]            # empty deltas are not forwarded
    assert finish == "stop"
    assert usage.prompt_tokens == 7 + 11
    assert usage.total_tokens == 7 + 11 + 3
    assert stream.closed is True
    kwargs = client.stream_calls[0]
    assert kwargs["output_config"] == {"effort": "high"}
    assert kwargs["max_tokens"] == 200
    for name in FORBIDDEN_KWARGS:
        assert name not in kwargs


def test_stream_step_closes_the_stream_when_the_iteration_raises():
    stream = _FakeStream(["partial"], _message("x"), raise_after=_rate_limit_error())
    client = _FakeAnthropicClient(stream_script=[stream])
    with pytest.raises(anthropic.RateLimitError):
        llm_client._stream_anthropic_step(client, HAIKU, "s", "u", 50, "low", False, lambda d: None)
    assert stream.closed is True


def test_stream_step_maps_max_tokens_to_length():
    stream = _FakeStream(["cut"], _message("cut", stop_reason="max_tokens"))
    client = _FakeAnthropicClient(stream_script=[stream])
    _usage_obj, finish = llm_client._stream_anthropic_step(
        client, HAIKU, "s", "u", 50, "low", False, lambda d: None)
    assert finish == "length"


def test_stream_json_mode_adds_the_system_line():
    stream = _FakeStream(["{}"], _message("{}"))
    client = _FakeAnthropicClient(stream_script=[stream])
    llm_client._stream_anthropic_step(client, HAIKU, "You are X.", "u", 50, "low", True, lambda d: None)
    assert client.stream_calls[0]["system"] == "You are X.\n\nRespond with one JSON object and nothing else."


def test_stream_completion_yields_the_deltas_and_logs_usage(harness):
    client = harness["make_client"]("PROD_ANTHROPIC_KEY_1", stream_script=[
        _FakeStream(["Hel", "lo ", "there"],
                    _message("Hello there", usage=_usage(input_tokens=10, output_tokens=4, cache_read=90))),
    ])
    chunks = _collect_stream([_step(effort="low")])
    assert chunks == ["Hel", "lo ", "there"]
    assert client.create_calls == []             # streaming never uses create()
    kwargs = client.stream_calls[0]
    assert kwargs["output_config"] == {"effort": "low"}
    assert kwargs["max_tokens"] == llm_client.DEFAULT_MAX_TOKENS     # low = no headroom
    record = harness["bus"].store[f"usage:anthropic:PROD_ANTHROPIC_KEY_1:{TODAY}"]
    assert record["tokens"] == 10 + 90 + 4


def test_stream_completion_hops_to_another_key_on_a_rate_limit_before_the_first_chunk(harness):
    harness["make_client"]("PROD_ANTHROPIC_KEY_1", stream_script=[_rate_limit_error("3")])
    harness["make_client"]("PROD_ANTHROPIC_KEY_2", stream_script=[_FakeStream(["second"], _message("second"))])
    chunks = _collect_stream([_step("PROD_ANTHROPIC_KEY_1"), _step("PROD_ANTHROPIC_KEY_2")])
    assert chunks == ["second"]
    assert _key_state(harness, "PROD_ANTHROPIC_KEY_1")["blocked"] is True     # held out by the balancer
    assert _key_state(harness, "PROD_ANTHROPIC_KEY_1")["in_flight"] == 0      # the lease was released


def test_stream_completion_falls_through_when_the_budget_is_spent_before_any_text(harness):
    """Thinking can use the whole budget: no text delta, stop_reason max_tokens.
    Nothing reached the caller yet, so the next step takes over."""
    harness["make_client"]("PROD_ANTHROPIC_KEY_1", stream_script=[
        _FakeStream([], _message(text=None, stop_reason="max_tokens"))])
    harness["make_client"]("PROD_ANTHROPIC_KEY_2", stream_script=[
        _FakeStream(["rescued"], _message("rescued"))])
    chunks = _collect_stream([_step("PROD_ANTHROPIC_KEY_1"), _step("PROD_ANTHROPIC_KEY_2")])
    assert chunks == ["rescued"]


def test_stream_completion_with_one_empty_length_step_is_exhausted(harness):
    harness["make_client"]("PROD_ANTHROPIC_KEY_1", stream_script=[
        _FakeStream([], _message(text=None, stop_reason="max_tokens"))])
    with pytest.raises(ChainExhaustedError):
        _collect_stream([_step("PROD_ANTHROPIC_KEY_1")])


def test_stream_completion_raises_on_a_mid_stream_failure(harness):
    harness["make_client"]("PROD_ANTHROPIC_KEY_1", stream_script=[
        _FakeStream(["partial "], _message("x"), raise_after=_status_error(529, "Overloaded"))])
    harness["make_client"]("PROD_ANTHROPIC_KEY_2", stream_script=[
        _FakeStream(["never"], _message("never"))])

    async def _run():
        got = []
        with pytest.raises(RuntimeError, match="failed mid-stream"):
            async for chunk in llm_client.stream_completion(
                    "s", "u", [_step("PROD_ANTHROPIC_KEY_1"), _step("PROD_ANTHROPIC_KEY_2")],
                    agent_name="PV-02 Test Agent"):
                got.append(chunk)
        return got

    assert asyncio.run(_run()) == ["partial "]


def test_stream_completion_does_not_mask_a_non_sdk_error(harness):
    """An error that is not an SDK status error (a bug in our own code or a
    bad argument) is surfaced, not retried on the next step.

    Not tested here, on purpose: a 400 from the SDK. In the streaming walker
    every SDK status error is in _TRANSIENT_ERRORS, so a 400 before the first
    chunk falls through to the next step (for Groq and OpenAI too). That is
    existing behaviour outside PV-02; see the PV-02 notes in PATCHES.md."""
    harness["make_client"]("PROD_ANTHROPIC_KEY_1", stream_script=[ValueError("our own bug")])
    second = harness["make_client"]("PROD_ANTHROPIC_KEY_2", stream_script=[
        _FakeStream(["never"], _message("never"))])
    with pytest.raises(RuntimeError, match="failed"):
        _collect_stream([_step("PROD_ANTHROPIC_KEY_1"), _step("PROD_ANTHROPIC_KEY_2")])
    assert second.call_count == 0


# ---------------------------------------------------------------------------
# 10. Wire level: the REAL SDK, only the HTTP transport faked.
# ---------------------------------------------------------------------------

def _wire_client(monkeypatch, handler):
    """Make llm_client's own `Anthropic(...)` construction use a mock
    transport, keeping every kwarg _get_anthropic() passes (timeout,
    max_retries, api_key)."""
    real = anthropic.Anthropic

    def _factory(**kwargs):
        return real(http_client=httpx2.Client(transport=httpx2.MockTransport(handler)), **kwargs)

    monkeypatch.setattr(llm_client, "Anthropic", _factory)
    monkeypatch.setattr(llm_client, "_client_cache", {})
    monkeypatch.setenv("PROD_ANTHROPIC_KEY_WIRE", "sk-wire-test")
    return llm_client._get_anthropic("PROD_ANTHROPIC_KEY_WIRE")


def _api_message(text="wire reply", stop_reason="end_turn", thinking_first=True, usage=None):
    content = []
    if thinking_first:
        content.append({"type": "thinking", "thinking": "", "signature": "sig"})
    if text is not None:
        content.append({"type": "text", "text": text})
    return {"id": "msg_1", "type": "message", "role": "assistant", "model": HAIKU,
            "content": content, "stop_reason": stop_reason, "stop_sequence": None,
            "usage": usage or {"input_tokens": 12, "output_tokens": 8,
                                "cache_creation_input_tokens": 3, "cache_read_input_tokens": 20}}


def test_wire_body_has_no_forbidden_fields_and_the_reply_parses(monkeypatch):
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx2.Response(200, json=_api_message())

    client = _wire_client(monkeypatch, handler)
    text, usage, finish, _h = llm_client._call_anthropic_step(
        client, HAIKU, "sys", "usr", max_tokens=500, effort="high", json_mode=True)

    body = bodies[0]
    assert body["model"] == HAIKU
    assert body["max_tokens"] == 500
    assert body["output_config"] == {"effort": "high"}
    assert body["messages"] == [{"role": "user", "content": "usr"}]
    assert body["system"].endswith("Respond with one JSON object and nothing else.")
    for name in FORBIDDEN_KWARGS:
        assert name not in body
    assert text == "wire reply"                      # the thinking block was skipped
    assert finish == "stop"
    assert usage.prompt_tokens == 12 + 3 + 20
    assert usage.prompt_tokens_details.cached_tokens == 20
    assert usage.total_tokens == 12 + 3 + 20 + 8


def test_wire_a_large_non_streaming_max_tokens_does_not_trip_the_sdk_guard(monkeypatch):
    """Left on its default timeout, the SDK refuses a non-streaming call whose
    max_tokens could run past 10 minutes (about 21,333 tokens and up) with a
    ValueError. The client from _get_anthropic() always carries an explicit
    timeout, so the retry at 4x the budget (up to the 128,000 catalog cap)
    can never hit that guard."""
    def handler(request):
        return httpx2.Response(200, json=_api_message())

    client = _wire_client(monkeypatch, handler)
    text, *_ = llm_client._call_anthropic_step(client, HAIKU, "s", "u", max_tokens=model_catalog.MODELS["haiku-5-5"]["max_output_tokens"])
    assert text == "wire reply"

    # The guard is real: a client left on the SDK's default timeout does raise.
    default_client = anthropic.Anthropic(
        api_key="k", max_retries=0,
        http_client=httpx2.Client(transport=httpx2.MockTransport(handler)))
    with pytest.raises(ValueError, match="Streaming is required"):
        default_client.messages.create(
            model=HAIKU, max_tokens=100_000, messages=[{"role": "user", "content": "x"}])


def test_wire_a_429_is_raised_not_retried_by_the_sdk(monkeypatch):
    attempts = []

    def handler(request):
        attempts.append(1)
        return httpx2.Response(
            429, headers={"retry-after": "3"},
            json={"type": "error", "error": {"type": "rate_limit_error", "message": "slow down"}})

    client = _wire_client(monkeypatch, handler)
    with pytest.raises(anthropic.RateLimitError) as info:
        llm_client._call_anthropic_step(client, HAIKU, "s", "u", max_tokens=50)
    assert len(attempts) == 1                         # max_retries=0
    assert llm_client._retry_after_seconds(info.value) == 3
    assert llm_client._status_code_from_exc(info.value) == 429
    assert classify_error(info.value) == ErrorBucket.RATE_LIMIT_WINDOW


def test_wire_streaming_request_and_events(monkeypatch):
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        events = [
            ("message_start", {"type": "message_start", "message": {
                "id": "msg_1", "type": "message", "role": "assistant", "model": HAIKU,
                "content": [], "stop_reason": None, "stop_sequence": None,
                "usage": {"input_tokens": 12, "output_tokens": 1,
                          "cache_creation_input_tokens": 0, "cache_read_input_tokens": 20}}}),
            ("content_block_start", {"type": "content_block_start", "index": 0,
                                     "content_block": {"type": "text", "text": ""}}),
            ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                     "delta": {"type": "text_delta", "text": "Hello"}}),
            ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                     "delta": {"type": "text_delta", "text": " stream"}}),
            ("content_block_stop", {"type": "content_block_stop", "index": 0}),
            ("message_delta", {"type": "message_delta",
                               "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                               "usage": {"output_tokens": 6}}),
            ("message_stop", {"type": "message_stop"}),
        ]
        payload = "".join(f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in events)
        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=payload.encode())

    client = _wire_client(monkeypatch, handler)
    got = []
    usage, finish = llm_client._stream_anthropic_step(
        client, HAIKU, "sys", "usr", 300, "medium", False, got.append)

    assert "".join(got) == "Hello stream"
    assert finish == "stop"
    assert usage.cache_read_input_tokens == 20
    assert usage.prompt_tokens == 32
    assert usage.completion_tokens == 6
    body = bodies[0]
    assert body["stream"] is True
    assert body["output_config"] == {"effort": "medium"}
    for name in FORBIDDEN_KWARGS:
        assert name not in body
