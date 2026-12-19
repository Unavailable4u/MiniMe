"""
codeagent/adapters/anthropic_native.py -- native Anthropic Messages API with tool use (patch PV-03).

Speaks the same neutral interface as adapters/openai_compat.py (codeagent/model_adapter.py): the same
`text_delta` / `tool_call` / `usage` events, the same ToolCall error codes, the same ModelAdapterError, the same
cooldown policy. Since PV-13 codeagent/loop.py selects it for the `anthropic` steps of the code agent's chain.

MAPPING
  * ToolSpec -> {"name", "description", "input_schema"}. tool_choice: auto -> {"type": "auto"}, none -> {"type":
    "none"}, required -> {"type": "any"}, a tool name -> {"type": "tool", "name": ...}.
  * system messages -> the top-level `system` list (one text block). Message.tool -> a `tool_result` block in the
    NEXT user turn (consecutive tool messages share one user turn; tool_result blocks come first).
  * Never sent (Haiku 5.5 answers HTTP 400): temperature, top_p, top_k, an assistant prefill. `request.temperature`
    is therefore ignored on purpose. Effort is the only knob: provider_options={"effort": "low|medium|high"}
    becomes output_config={"effort": ...}; absent, the API default applies. Thinking is adaptive (no parameter).
  * The stream is read as RAW events (messages.create(stream=True)), so the code below sees exactly what the
    fixtures in the tests contain: message_start, content_block_start/delta/stop, message_delta, message_stop, error.
    Text is yielded as it arrives. A tool call is yielded once, complete, after the stream ends. Usage is last.

REPLAY RULE. When an earlier assistant turn goes back to the API during a tool loop, its content blocks are sent
EXACTLY as received (thinking blocks and their signatures included), never rebuilt from text. The neutral Message
has no field for raw blocks, so the adapter remembers them itself, keyed by the set of tool-call ids of that turn
(an LRU of 512 turns per adapter instance). KNOWN LIMIT: after a process restart, or on another adapter instance,
that memory is gone and the turn is rebuilt from text + tool_use blocks, WITHOUT thinking. Whether Haiku 5.5 accepts
that when thinking was on is not verified against the live API: if it does not, carry the raw blocks in the run
buffer (a loop/Message change) instead.

CACHING. cache_control {"type": "ephemeral"} is put on the system prompt, on the LAST tool definition (this caches
all tools) and on the last block of the last user-role message, so a repeated turn reads the unchanged prefix from
cache (read 0.1x input, 5-minute write 1.25x). That is three of the four allowed breakpoints. Cache reads and
writes still count toward the 100,000-token billing threshold, so keep the agent's context under
LONG_CONTEXT_TOKEN_LIMIT (about 75,000 estimated tokens) or route to the `long` slot (PV-10 does the routing).

USAGE. Usage.input is the TOTAL prompt (input + cache writes + cache reads), Usage.cached_input the cache reads:
the same adaptation as utils/llm_client._AnthropicUsage (PV-02) and eo/credits.py.

LEASES (PV-13). A step that names a key pool and builds its own client takes a lease from utils/key_balancer.py for every
request, exactly as adapters/openai_compat.py does (it owns the shared helper `stream_leased`; read LEASES there): the
balancer picks the key, the client is built for it, the lease is released once with the outcome and Retry-After, and a
busy pool is given up before any request so the next endpoint (or the loop's next provider) takes over.

KEYS AND COOLDOWNS. Same as the OpenAI-compatible adapter (Endpoint.note_failure mirrors
llm_client._handle_transient_error); the client comes from utils.llm_client._get_anthropic(key_env, timeout) (PV-02:
max_retries=0, catalog key reader) unless a client is passed in. Logging never includes prompts, arguments, tool
output or provider error text.
"""
from __future__ import annotations

import asyncio
import logging
import threading
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, AsyncIterator, Mapping, Sequence

from codeagent.adapters import toolcalls
from codeagent.adapters.openai_compat import (
    _NO_FALLBACK,
    _THREAD_NAME,
    Endpoint,
    _close,
    _g,
    _IdIssuer,
    _int,
    _llm_client,
    stream_leased,
    _strict_json_object,
)
from codeagent.model_adapter import (
    Message,
    ModelAdapter,
    ModelAdapterError,
    ModelEvent,
    ModelRequest,
    TextDelta,
    ToolCall,
    ToolSpec,
    Usage,
)
from utils.llm_errors import ErrorBucket

log = logging.getLogger("codeagent.adapter")

PROVIDER = "anthropic"
DEFAULT_MAX_TOKENS = 8192            # the Messages API requires max_tokens; used when the request has none
LONG_CONTEXT_TOKEN_LIMIT = 75_000    # keep context below this (100,000 billing threshold minus a safety margin)
_REPLAY_CAP = 512
_EFFORTS = ("low", "medium", "high")
_CACHE = {"type": "ephemeral"}

_STOP_MAP = {"end_turn": "end_turn", "stop_sequence": "end_turn", "tool_use": "tool_use", "max_tokens": "max_tokens",
             "model_context_window_exceeded": "max_tokens", "refusal": "end_turn", "pause_turn": "end_turn"}

# in-band stream `error` event types -> the HTTP status the same error carries on a normal response
_ERROR_EVENT_STATUS = {"overloaded_error": 529, "api_error": 500, "rate_limit_error": 429,
                        "authentication_error": 401, "permission_error": 403, "invalid_request_error": 400,
                        "not_found_error": 404, "request_too_large": 413, "timeout_error": 504}


class _StreamErrorEvent(Exception):
    """An `error` event received inside an otherwise healthy stream, shaped so classify_error() reads it."""

    def __init__(self, kind: str, status_code: int):
        super().__init__(kind)
        self.status_code = status_code
        self.body = {"error": {"type": kind}}


# ---------------------------------------------------------------------------------------------
# request conversion
# ---------------------------------------------------------------------------------------------

def to_anthropic_tool(spec: ToolSpec) -> dict:
    return {"name": spec.name, "description": spec.description, "input_schema": dict(spec.input_schema)}


def _tool_choice(choice: str) -> dict:
    if choice == "auto":
        return {"type": "auto"}
    if choice == "none":
        return {"type": "none"}
    if choice == "required":
        return {"type": "any"}
    return {"type": "tool", "name": choice}


def _text_block(text: str) -> dict:
    return {"type": "text", "text": text}


class _History:
    """Per-adapter memory: raw assistant blocks for replay, and neutral-id -> wire-id where they differ."""

    def __init__(self):
        self.replay: "OrderedDict[frozenset, list]" = OrderedDict()
        self.wire_ids: "OrderedDict[str, str]" = OrderedDict()

    def remember(self, ids: Sequence[str], blocks: list, wire: Mapping[str, str]) -> None:
        if ids:
            self.replay[frozenset(ids)] = blocks
            while len(self.replay) > _REPLAY_CAP:
                self.replay.popitem(last=False)
        for neutral, original in wire.items():
            self.wire_ids[neutral] = original
        while len(self.wire_ids) > _REPLAY_CAP * 4:
            self.wire_ids.popitem(last=False)

    def wire(self, call_id: str) -> str:
        return self.wire_ids.get(call_id, call_id)


def _rebuilt_assistant_blocks(m: Message, hist: _History) -> list:
    blocks: list = []
    if m.content:
        blocks.append(_text_block(m.content))
    for c in m.tool_calls:
        blocks.append({"type": "tool_use", "id": hist.wire(c.id), "name": c.name,
                       "input": dict(c.arguments) if c.arguments is not None else {}})
    return blocks


def to_anthropic_messages(messages: Sequence[Message], hist: "_History | None" = None) -> "tuple[list, list]":
    """(system blocks, messages). System text is joined; roles alternate because adjacent same-role blocks merge."""
    hist = hist or _History()
    system_parts: list = []
    turns: list = []                                   # [role, [blocks]]

    def add(role: str, blocks: list) -> None:
        if not blocks:
            return
        if turns and turns[-1][0] == role:
            turns[-1][1].extend(blocks)
        else:
            turns.append([role, list(blocks)])

    for m in messages:
        if m.role == "system":
            if m.content:
                system_parts.append(m.content)
        elif m.role == "user":
            if m.content:
                add("user", [_text_block(m.content)])
        elif m.role == "assistant":
            raw = hist.replay.get(frozenset(c.id for c in m.tool_calls)) if m.tool_calls else None
            add("assistant", [dict(b) for b in raw] if raw is not None else _rebuilt_assistant_blocks(m, hist))
        else:                                          # tool result -> next user turn, ahead of any text
            result = {"type": "tool_result", "tool_use_id": hist.wire(m.tool_call_id or ""), "content": m.content}
            if turns and turns[-1][0] == "user":
                at = 0
                while at < len(turns[-1][1]) and turns[-1][1][at].get("type") == "tool_result":
                    at += 1
                turns[-1][1].insert(at, result)
            else:
                add("user", [result])
    system = [{"type": "text", "text": "\n\n".join(system_parts), "cache_control": dict(_CACHE)}] if system_parts else []
    out = [{"role": role, "content": blocks} for role, blocks in turns]
    for msg in reversed(out):                          # cache breakpoint: last block of the last user message
        if msg["role"] == "user":
            msg["content"][-1] = {**msg["content"][-1], "cache_control": dict(_CACHE)}
            break
    return system, out


# ---------------------------------------------------------------------------------------------
# one stream's state
# ---------------------------------------------------------------------------------------------

class _StreamState:
    """Accumulates raw Anthropic events. Not thread-safe; used from the loop side only."""

    def __init__(self, endpoint: Endpoint, request: ModelRequest, hist: _History):
        self.endpoint = endpoint
        self.offered = tuple(t.name for t in request.tools)
        self.hist = hist
        self.blocks: "dict[int, dict]" = {}
        self.order: list = []
        self.stop_reason: "str | None" = None
        self.usage_start: Any = None
        self.output_tokens: "int | None" = None
        self.served_model: "str | None" = None
        self.saw_start = False
        self.ended = False
        self.ids = _IdIssuer()

    def feed(self, ev: Any) -> list:
        kind = _g(ev, "type")
        out: list = []
        if kind == "message_start":
            self.saw_start = True
            msg = _g(ev, "message")
            self.usage_start = _g(msg, "usage")
            if _g(msg, "model"):
                self.served_model = str(_g(msg, "model"))
        elif kind == "content_block_start":
            idx = _g(ev, "index", len(self.order))
            cb = _g(ev, "content_block")
            block = {"type": _g(cb, "type", "text")}
            if block["type"] == "tool_use":
                block.update(id=str(_g(cb, "id", "")), name=str(_g(cb, "name", "")), _json=[])
            elif block["type"] == "thinking":
                block.update(thinking=str(_g(cb, "thinking", "")), signature=str(_g(cb, "signature", "")))
            elif block["type"] == "redacted_thinking":
                block["data"] = str(_g(cb, "data", ""))
            else:
                block["text"] = str(_g(cb, "text", ""))
            self.blocks[idx] = block
            self.order.append(idx)
            if block["type"] == "text" and block["text"]:
                out.append(TextDelta(block["text"]))
        elif kind == "content_block_delta":
            block = self.blocks.get(_g(ev, "index"))
            delta = _g(ev, "delta")
            dtype = _g(delta, "type")
            if block is None:
                return out
            if dtype == "text_delta":
                piece = str(_g(delta, "text", ""))
                block["text"] = block.get("text", "") + piece
                if piece:
                    out.append(TextDelta(piece))
            elif dtype == "input_json_delta":
                block.setdefault("_json", []).append(str(_g(delta, "partial_json", "")))
            elif dtype == "thinking_delta":
                block["thinking"] = block.get("thinking", "") + str(_g(delta, "thinking", ""))
            elif dtype == "signature_delta":
                block["signature"] = str(_g(delta, "signature", ""))
        elif kind == "message_delta":
            reason = _g(_g(ev, "delta"), "stop_reason")
            if reason:
                self.stop_reason = str(reason)
            u = _g(ev, "usage")
            if _g(u, "output_tokens") is not None:
                self.output_tokens = _int(_g(u, "output_tokens"))
        elif kind == "message_stop":
            self.ended = True
        elif kind == "error":
            etype = str(_g(_g(ev, "error"), "type", "api_error"))
            raise _StreamErrorEvent(etype, _ERROR_EVENT_STATUS.get(etype, 500))
        return out

    # -- end of stream --------------------------------------------------------------------------

    def finish(self) -> list:
        calls: list = []
        raw_blocks: list = []
        wire: dict = {}
        for idx in self.order:
            b = self.blocks[idx]
            t = b["type"]
            if t == "tool_use":
                call, replay_input = self._tool_call(b, wire)
                calls.append(call)
                raw_blocks.append({"type": "tool_use", "id": b["id"], "name": b["name"], "input": replay_input})
            elif t == "text":
                if b.get("text"):
                    raw_blocks.append({"type": "text", "text": b["text"]})
            elif t == "thinking":
                raw_blocks.append({"type": "thinking", "thinking": b.get("thinking", ""),
                                   "signature": b.get("signature", "")})
            elif t == "redacted_thinking":
                raw_blocks.append({"type": "redacted_thinking", "data": b.get("data", "")})
        self.hist.remember([c.id for c in calls], raw_blocks, wire)
        return [*calls, self.usage_event(bool(calls))]

    def _tool_call(self, b: dict, wire: dict) -> "tuple[ToolCall, dict]":
        provider_id = b["id"]
        call_id = self.ids.issue(provider_id)
        if call_id != provider_id and provider_id:
            wire[call_id] = provider_id
        raw = "".join(b.get("_json") or []) or "{}"
        raw_name = (b.get("name") or "").strip()
        if not raw_name:
            return ToolCall(call_id, "", None, raw, error="missing_name"), {}
        name = toolcalls.norm_name(raw_name, self.offered)
        if name is None:
            return ToolCall(call_id, toolcalls.norm_name(raw_name, None) or raw_name, None, raw,
                            error="unknown_tool"), {}
        if self.stop_reason == "max_tokens" and not _strict_json_object(raw):
            return ToolCall(call_id, name, None, raw, error="truncated_arguments"), {}
        args, repaired = toolcalls.parse_arguments(raw)
        if args is None:
            return ToolCall(call_id, name, None, raw, error="malformed_arguments"), {}
        return ToolCall(call_id, name, args, raw, repair="repaired" if (repaired or name != raw_name) else None), args

    def usage_event(self, emitted_calls: bool) -> Usage:
        stop = _STOP_MAP.get(self.stop_reason or "", "tool_use" if emitted_calls else "end_turn")
        u = self.usage_start
        if u is None and self.output_tokens is None:
            return Usage(0, 0, 0, False, self.served_model or self.endpoint.model, self.endpoint.provider, stop,
                         self.stop_reason)
        read, write = _int(_g(u, "cache_read_input_tokens", 0)), _int(_g(u, "cache_creation_input_tokens", 0))
        total_in = _int(_g(u, "input_tokens", 0)) + read + write
        out_tokens = self.output_tokens if self.output_tokens is not None else _int(_g(u, "output_tokens", 0))
        return Usage(total_in, read, out_tokens, True, self.served_model or self.endpoint.model,
                     self.endpoint.provider, stop, self.stop_reason)


# ---------------------------------------------------------------------------------------------
# endpoint and adapter
# ---------------------------------------------------------------------------------------------

@dataclass
class AnthropicEndpoint(Endpoint):
    """Endpoint whose client comes from utils.llm_client._get_anthropic (PV-02) unless one is passed in."""

    def resolve_client(self) -> Any:
        if self.client is not None:
            return self.client
        if not self.key_env:
            return None
        return _llm_client()._get_anthropic(self.key_env, self.timeout_s)


class AnthropicNativeAdapter(ModelAdapter):
    """See the module docstring. Build with `single(...)` or `from_chain(...)`."""

    def __init__(self, endpoints: Sequence[Endpoint]):
        if not endpoints:
            raise ValueError("an adapter needs at least one endpoint")
        self.endpoints = tuple(endpoints)
        self._hist = _History()

    @classmethod
    def single(cls, model: str, *, client: Any = None, key_env: "str | None" = None,
               timeout_s: "float | None" = None) -> "AnthropicNativeAdapter":
        if client is None and not key_env:
            raise ValueError("single() needs a client or a key_env")
        return cls([AnthropicEndpoint(PROVIDER, model, key_env, timeout_s, client)])

    @classmethod
    def from_chain(cls, chain: Sequence[Mapping[str, Any]]) -> "AnthropicNativeAdapter":
        eps = []
        for s in chain:
            if s.get("provider") != PROVIDER:
                raise ValueError(f"provider {s.get('provider')!r} is not Anthropic")
            eps.append(AnthropicEndpoint(PROVIDER, s["model"], s.get("key_env"), s.get("timeout"), pool=s.get("pool")))
        return cls(eps)

    async def stream(self, request: ModelRequest) -> AsyncIterator[ModelEvent]:
        last: "ModelAdapterError | None" = None
        for index, ep in enumerate(self.endpoints):
            if ep.cooling_down():
                log.info("skipping %s:%s (cooling down)", ep.provider, ep.model)
                continue
            try:
                if ep.leasable:
                    events = stream_leased(self, ep, request, last=index == len(self.endpoints) - 1)
                else:
                    client = ep.resolve_client()
                    if client is None:
                        log.info("skipping %s:%s (no key)", ep.provider, ep.model)
                        continue
                    events = self._stream_one(ep, client, request)
                try:
                    async for ev in events:
                        yield ev
                finally:
                    await events.aclose()                # a closed stream gives its lease back now, not at garbage collection
                return
            except ModelAdapterError as err:
                last = err
                if err.emitted_output or err.bucket in _NO_FALLBACK:
                    raise
                log.warning("%s:%s failed before any output (%s, status=%s); trying the next step",
                            ep.provider, ep.model, err.bucket.name, err.status_code)
        if last is not None:
            raise last
        raise ModelAdapterError(ErrorBucket.TRANSIENT_NETWORK, code="provider_unavailable",
                                message="No model is available right now. Please try again in a moment.")

    def _create_kwargs(self, ep: Endpoint, request: ModelRequest) -> dict:
        system, messages = to_anthropic_messages(request.messages, self._hist)
        kw: dict = {"model": ep.model, "max_tokens": request.max_tokens or DEFAULT_MAX_TOKENS,
                    "messages": messages, "stream": True}
        if system:
            kw["system"] = system
        if request.tools:
            tools = [to_anthropic_tool(t) for t in request.tools]
            tools[-1] = {**tools[-1], "cache_control": dict(_CACHE)}
            kw["tools"] = tools
            kw["tool_choice"] = _tool_choice(request.tool_choice)
        effort = (request.provider_options or {}).get("effort")
        if effort in _EFFORTS:
            kw["output_config"] = {"effort": effort}
        return kw

    @staticmethod
    def _configured(client: Any, timeout: "float | None") -> Any:
        opts: dict = {"max_retries": 0}
        if timeout is not None:
            opts["timeout"] = timeout
        with_options = getattr(client, "with_options", None)
        return with_options(**opts) if callable(with_options) else client

    async def _stream_one(self, ep: Endpoint, client: Any, request: ModelRequest) -> AsyncIterator[ModelEvent]:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue()
        stop = threading.Event()
        holder: dict = {}
        kwargs = self._create_kwargs(ep, request)
        bound = self._configured(client, request.timeout_s if request.timeout_s is not None else ep.timeout_s)

        def put(item):
            try:
                loop.call_soon_threadsafe(queue.put_nowait, item)
            except RuntimeError:                              # the loop is gone: nobody is listening
                pass

        def work():
            try:
                response = bound.messages.create(**kwargs)
                holder["stream"] = response
                for event in response:
                    if stop.is_set():
                        break
                    put(("event", event))
                put(("end", None))
            except BaseException as exc:                     # noqa: BLE001 -- classified on the loop side
                if not stop.is_set():
                    put(("error", exc))
            finally:
                _close(holder.get("stream"))

        thread = threading.Thread(target=work, name=_THREAD_NAME, daemon=True)
        thread.start()
        state = _StreamState(ep, request, self._hist)
        emitted = False
        try:
            while True:
                kind, payload = await queue.get()
                if kind == "event":
                    try:
                        events = state.feed(payload)
                    except _StreamErrorEvent as exc:
                        raise ModelAdapterError.from_exception(exc, provider=ep.provider, model=ep.model,
                                                               emitted_output=emitted) from exc
                    for ev in events:
                        emitted = True
                        yield ev
                elif kind == "end":
                    if not state.saw_start or not (state.ended or state.stop_reason):
                        raise self._incomplete(ep, emitted)
                    for ev in state.finish():
                        yield ev
                    return
                else:
                    raise ModelAdapterError.from_exception(payload, provider=ep.provider, model=ep.model,
                                                           emitted_output=emitted) from payload
        except ModelAdapterError as err:
            if err.__cause__ is not None and not err.emitted_output:
                ep.note_failure(err.__cause__, err.bucket)
            raise
        finally:
            stop.set()
            _close(holder.get("stream"))

    @staticmethod
    def _incomplete(ep: Endpoint, emitted: bool) -> ModelAdapterError:
        return ModelAdapterError(ErrorBucket.TRANSIENT_NETWORK, code="stream_incomplete", provider=ep.provider,
                                 model=ep.model, emitted_output=emitted,
                                 message="A temporary connection issue interrupted this step. Please try again.")
