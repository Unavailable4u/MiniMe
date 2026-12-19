"""PV-03: tests for codeagent/adapters/anthropic_native.py. Hand-written event streams, no network.

The golden tests feed the Anthropic adapter a recorded-style raw event stream and the OpenAI-compatible adapter the
equivalent chunks, and require the same neutral events."""
import asyncio
import threading
import time
from types import SimpleNamespace as NS

import anthropic
import httpx2
import pytest

from codeagent import adapters
from codeagent.adapters import anthropic_native as an
from codeagent.adapters import openai_compat as oc
from codeagent.model_adapter import (Message, ModelAdapterError, ModelRequest, TextDelta, ToolCall, ToolSpec,
                                     Usage, collect)
from utils.llm_errors import ErrorBucket

TOOL = ToolSpec("read_file", "Read a file.", {"type": "object", "properties": {"path": {"type": "string"}},
                                              "required": ["path"]})


# ---- fixtures ----------------------------------------------------------------------------------------------

def start(inp=100, out=1, read=0, write=0):
    return NS(type="message_start", message=NS(model="claude-haiku-5-5", usage=NS(
        input_tokens=inp, output_tokens=out, cache_read_input_tokens=read, cache_creation_input_tokens=write)))


def block_start(i, **cb):
    return NS(type="content_block_start", index=i, content_block=NS(**cb))


def delta(i, **d):
    return NS(type="content_block_delta", index=i, delta=NS(**d))


def end(reason, out):
    return [NS(type="content_block_stop", index=0), NS(type="message_delta", delta=NS(stop_reason=reason),
                                                       usage=NS(output_tokens=out)), NS(type="message_stop")]


TEXT_RUN = [start(120, read=80), block_start(0, type="text", text=""),
            delta(0, type="text_delta", text="Hello "), delta(0, type="text_delta", text="world")] + end("end_turn", 7)

TOOL_RUN = [start(150, write=40), block_start(0, type="thinking", thinking="", signature=""),
            delta(0, type="thinking_delta", thinking="I should read it."), delta(0, type="signature_delta", signature="SIG1"),
            NS(type="content_block_stop", index=0),
            block_start(1, type="text", text=""), delta(1, type="text_delta", text="Reading."),
            NS(type="content_block_stop", index=1),
            block_start(2, type="tool_use", id="toolu_01ABC", name="read_file", input={}),
            delta(2, type="input_json_delta", partial_json=""), delta(2, type="input_json_delta", partial_json='{"pa'),
            delta(2, type="input_json_delta", partial_json='th": "a.py"}'),
            NS(type="content_block_stop", index=2)] + end("tool_use", 33)[1:]


class FakeStream:
    def __init__(self, events, gate=None):
        self.events, self.gate, self.closed = events, gate, False

    def __iter__(self):
        for e in self.events:
            if self.gate is not None:
                self.gate.wait(5)
            yield e

    def close(self):
        self.closed = True
        if self.gate is not None:
            self.gate.set()


class FakeClient:
    def __init__(self, *runs, raises=None):
        self.runs, self.calls, self.raises, self.streams = list(runs), [], raises, []
        self.messages = NS(create=self._create)

    def _create(self, **kw):
        self.calls.append(kw)
        if self.raises is not None:
            raise self.raises
        s = FakeStream(self.runs.pop(0))
        self.streams.append(s)
        return s


def run(adapter, request):
    return asyncio.run(collect(adapter, request))


def adapter_for(client):
    return an.AnthropicNativeAdapter.single("claude-haiku-5-5", client=client)


def req(*msgs, tools=(), **kw):
    return ModelRequest(tuple(msgs), tuple(tools), **kw)


# ---- golden: same neutral events as the OpenAI-compatible adapter --------------------------------------------

def _oc_chunk(content=None, tool_calls=None, finish=None, usage=None):
    ch = NS(delta=NS(content=content, tool_calls=tool_calls), finish_reason=finish)
    return NS(choices=[ch], usage=usage, model="m")


class OAIClient:
    def __init__(self, chunks):
        self.chunks = chunks
        self.chat = NS(completions=NS(create=lambda **kw: iter(self.chunks)))


def test_text_run_matches_openai_adapter():
    got = run(adapter_for(FakeClient(TEXT_RUN)), req(Message.user("hi")))
    oai = OAIClient([_oc_chunk("Hello "), _oc_chunk("world"), _oc_chunk(finish="stop"),
                     _oc_chunk(usage=NS(prompt_tokens=200, completion_tokens=7,
                                        prompt_tokens_details=NS(cached_tokens=80)))])
    want = run(oc.OpenAICompatAdapter.single("m", client=oai), req(Message.user("hi")))
    assert got.text == want.text == "Hello world"
    assert [type(e) for e in got.events][-1] is Usage
    g, w = got.usage, want.usage
    assert (g.input, g.cached_input, g.output, g.stop_reason, g.reported) == (200, 80, 7, "end_turn", True)
    assert (g.input, g.cached_input, g.output, g.stop_reason) == (w.input, w.cached_input, w.output, w.stop_reason)


def test_usage_counts_cache_writes_in_the_prompt_total():
    got = run(adapter_for(FakeClient(TOOL_RUN)), req(Message.user("hi"), tools=[TOOL]))
    assert (got.usage.input, got.usage.cached_input, got.usage.output) == (190, 0, 33)


def test_tool_run_matches_openai_adapter():
    got = run(adapter_for(FakeClient(TOOL_RUN)), req(Message.user("go"), tools=[TOOL]))
    oai = OAIClient([
        _oc_chunk("Reading."),
        _oc_chunk(tool_calls=[NS(index=0, id="toolu_01ABC", function=NS(name="read_file", arguments='{"path"'))]),
        _oc_chunk(tool_calls=[NS(index=0, id=None, function=NS(name=None, arguments=': "a.py"}'))], finish="tool_calls"),
        _oc_chunk(usage=NS(prompt_tokens=190, completion_tokens=33))])
    want = run(oc.OpenAICompatAdapter.single("m", client=oai), req(Message.user("go"), tools=[TOOL]))
    assert got.text == want.text == "Reading."
    assert [c.as_dict() for c in got.tool_calls] == [c.as_dict() for c in want.tool_calls]
    assert got.tool_calls[0].arguments == {"path": "a.py"} and got.tool_calls[0].repair is None
    assert got.usage.stop_reason == want.usage.stop_reason == "tool_use"
    assert [type(e) for e in got.events] == [TextDelta, ToolCall, Usage]       # tool call after text, usage last


# ---- tool round trip: replay rule, tool_result placement, caching -----------------------------------------

def test_tool_round_trip_replays_blocks_exactly_and_places_tool_results():
    client = FakeClient(TOOL_RUN, TEXT_RUN)
    ad = adapter_for(client)
    first = run(ad, req(Message.system("sys"), Message.user("go"), tools=[TOOL]))
    call = first.tool_calls[0]
    second_req = req(Message.system("sys"), Message.user("go"),
                     Message.assistant(first.text, first.tool_calls), Message.tool(call.id, "print('x')"),
                     Message.user("thanks"), tools=[TOOL])
    run(ad, second_req)
    kw = client.calls[1]
    assistant = kw["messages"][1]
    assert assistant["role"] == "assistant"
    assert assistant["content"] == [
        {"type": "thinking", "thinking": "I should read it.", "signature": "SIG1"},
        {"type": "text", "text": "Reading."},
        {"type": "tool_use", "id": "toolu_01ABC", "name": "read_file", "input": {"path": "a.py"}}]
    user = kw["messages"][2]
    assert user["role"] == "user"
    assert user["content"][0]["type"] == "tool_result" and user["content"][0]["tool_use_id"] == "toolu_01ABC"
    assert user["content"][1]["type"] == "text"                                # tool_result first, then the text
    assert [m["role"] for m in kw["messages"]] == ["user", "assistant", "user"]


def test_cache_control_on_system_last_tool_and_last_user_block():
    client = FakeClient(TEXT_RUN)
    other = ToolSpec("write_file", "Write.", {"type": "object"})
    run(adapter_for(client), req(Message.system("sys"), Message.user("a"), tools=[TOOL, other]))
    kw = client.calls[0]
    assert kw["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert "cache_control" not in kw["tools"][0] and kw["tools"][-1]["cache_control"] == {"type": "ephemeral"}
    assert kw["messages"][-1]["content"][-1]["cache_control"] == {"type": "ephemeral"}


def test_unreplayed_assistant_turn_is_rebuilt_from_text_and_tool_use():
    client = FakeClient(TEXT_RUN)
    call = ToolCall("toolu_X", "read_file", {"path": "b"})
    run(adapter_for(client), req(Message.user("go"), Message.assistant("hm", (call,)), Message.tool("toolu_X", "ok"),
                                 tools=[TOOL]))
    assert client.calls[0]["messages"][1]["content"] == [
        {"type": "text", "text": "hm"}, {"type": "tool_use", "id": "toolu_X", "name": "read_file", "input": {"path": "b"}}]


def test_request_never_carries_what_haiku_rejects():
    client = FakeClient(TEXT_RUN)
    run(adapter_for(client), req(Message.user("hi"), temperature=0.7, max_tokens=300,
                                 provider_options={"effort": "low", "top_k": 5}))
    kw = client.calls[0]
    for forbidden in ("temperature", "top_p", "top_k", "thinking"):
        assert forbidden not in kw
    assert kw["max_tokens"] == 300 and kw["output_config"] == {"effort": "low"} and kw["stream"] is True
    assert kw["messages"][-1]["role"] == "user"                                # no assistant prefill


def test_tool_choice_mapping():
    assert an._tool_choice("auto") == {"type": "auto"} and an._tool_choice("none") == {"type": "none"}
    assert an._tool_choice("required") == {"type": "any"}
    assert an._tool_choice("read_file") == {"type": "tool", "name": "read_file"}


# ---- fail-closed tool calls ---------------------------------------------------------------------------------

def _tool_events(name, parts, reason):
    ev = [start(), block_start(0, type="tool_use", id="toolu_1", name=name, input={})]
    ev += [delta(0, type="input_json_delta", partial_json=p) for p in parts]
    return ev + end(reason, 5)


@pytest.mark.parametrize("name,parts,reason,code", [
    ("read_file", ['{"path": "a'], "max_tokens", "truncated_arguments"),
    ("read_file", ["not json at all"], "tool_use", "malformed_arguments"),
    ("rm_rf", ["{}"], "tool_use", "unknown_tool"),
])
def test_unusable_calls_fail_closed(name, parts, reason, code):
    got = run(adapter_for(FakeClient(_tool_events(name, parts, reason))), req(Message.user("x"), tools=[TOOL]))
    assert got.tool_calls[0].error == code and got.tool_calls[0].arguments is None


# ---- cancel, errors -----------------------------------------------------------------------------------------

def test_cancel_mid_stream_closes_the_provider_stream():
    gate = threading.Event()
    stream = FakeStream(TEXT_RUN, gate=gate)
    client = NS(messages=NS(create=lambda **kw: stream))
    seen = []

    async def go():
        agen = adapter_for(client).stream(req(Message.user("hi")))
        gate.set()
        async for ev in agen:
            seen.append(ev)
            break                                   # the consumer leaves after the first event
        await agen.aclose()

    asyncio.run(go())
    deadline = time.time() + 3
    while not stream.closed and time.time() < deadline:
        time.sleep(0.01)
    assert seen and stream.closed


def _status_error(cls, status, headers=None):
    resp = httpx2.Response(status, headers=headers or {}, request=httpx2.Request("POST", "https://api.anthropic.com/v1/messages"))
    return cls("boom", response=resp, body={"type": "error", "error": {"type": "rate_limit_error"}})


def test_429_becomes_a_rate_limit_error_with_retry_after():
    client = FakeClient(raises=_status_error(anthropic.RateLimitError, 429, {"retry-after": "3"}))
    with pytest.raises(ModelAdapterError) as ei:
        run(adapter_for(client), req(Message.user("hi")))
    e = ei.value
    assert e.bucket is ErrorBucket.RATE_LIMIT_WINDOW and e.status_code == 429 and e.retry_after_s == 3.0
    assert e.emitted_output is False and e.provider == "anthropic"
    assert "boom" not in str(e)                                                # provider text never reaches the message


def test_401_is_permanent_auth_and_falls_through_to_the_next_step():
    bad = FakeClient(raises=_status_error(anthropic.AuthenticationError, 401))
    ad = an.AnthropicNativeAdapter([an.AnthropicEndpoint("anthropic", "m1", client=bad),
                                    an.AnthropicEndpoint("anthropic", "m2", client=FakeClient(TEXT_RUN))])
    assert run(ad, req(Message.user("hi"))).text == "Hello world"


def test_in_band_overloaded_error_after_output_is_not_retried_elsewhere():
    events = [start(), block_start(0, type="text", text=""), delta(0, type="text_delta", text="par"),
              NS(type="error", error=NS(type="overloaded_error"))]
    ad = an.AnthropicNativeAdapter([an.AnthropicEndpoint("anthropic", "m1", client=FakeClient(events)),
                                    an.AnthropicEndpoint("anthropic", "m2", client=FakeClient(TEXT_RUN))])
    with pytest.raises(ModelAdapterError) as ei:
        run(ad, req(Message.user("hi")))
    assert ei.value.emitted_output is True and ei.value.bucket is ErrorBucket.TRANSIENT_NETWORK


def test_stream_that_ends_early_is_incomplete():
    with pytest.raises(ModelAdapterError) as ei:
        run(adapter_for(FakeClient([start(), block_start(0, type="text", text="")])), req(Message.user("hi")))
    assert ei.value.code == "stream_incomplete"


def test_missing_usage_is_unreported_not_an_error():
    ev = [NS(type="message_start", message=NS(model="m", usage=None)), block_start(0, type="text", text="x"),
          NS(type="message_delta", delta=NS(stop_reason="end_turn"), usage=None), NS(type="message_stop")]
    got = run(adapter_for(FakeClient(ev)), req(Message.user("hi")))
    assert got.usage.reported is False and (got.usage.input, got.usage.output) == (0, 0)


# ---- registration -------------------------------------------------------------------------------------------

def test_registered_lazily_and_only_providers_py_names_it():
    assert adapters.adapter_class("anthropic_native") is an.AnthropicNativeAdapter
    assert adapters.adapter_class("openai_compat") is oc.OpenAICompatAdapter
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[2] / "codeagent"
    users = [p.name for p in root.glob("*.py") if "anthropic_native" in p.read_text(encoding="utf-8")]
    # PV-13: codeagent/providers.py is the one place that names the adapter (adapter_kind); loop.py, hello.py and
    # wiring.py reach it through that, so a second file naming it is a second place to keep in step.
    assert users == ["providers.py"], users


def test_from_chain_rejects_other_providers():
    with pytest.raises(ValueError):
        an.AnthropicNativeAdapter.from_chain([{"provider": "groq", "model": "m", "key_env": "K"}])
