"""
tests/unit/test_effort.py -- PV-08 (provider_consolidation_guide.md, 4.5).

Reasoning effort by run mode, against the REAL utils/llm_client.py (only the
provider client at the very edge is faked, as in test_llm_client_anthropic.py).

What this pins:

  1. Catalog helpers: model_key_for(), effort_values(), reasoning_headroom(),
     REASONING_HEADROOM (the Anthropic row is the PV-02 table).
  2. Resolution: a step's "effort_class" (none counts as "standard", as in
     every hardcoded chain until PV-10) and the run mode give EFFORT_TABLE's
     level, turned into the provider's own value; an explicit valid "effort"
     wins; a model the catalog does not know is left alone; the caller's chain
     is never mutated.
  3. What reaches the wire, for Groq gpt-oss, Gemini and Anthropic, on the
     blocking AND the streaming path, in every run mode.
  4. max_tokens headroom for reasoning, capped at the catalog's maximum.
  5. The run mode reaches llm_client through run_settings, including from a
     pool thread that carries only the session id.

Run standalone:
    python -m pytest tests/unit/test_effort.py -v
"""
import asyncio
import itertools
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from eo import model_catalog
from eo import run_settings as rs
from utils import llm_client

GPT_OSS_120B = "openai/gpt-oss-120b"
GPT_OSS_20B = "openai/gpt-oss-20b"
GEMINI = "gemini-3.1-flash-lite"
HAIKU = "claude-haiku-5-5"

MODEL_IDS = {"groq": GPT_OSS_120B, "gemini": GEMINI, "anthropic": HAIKU}
KEY_OF = {"groq": "gpt-oss-120b", "gemini": "gemini-3-1-flash-lite", "anthropic": "haiku-5-5"}


# ---------------------------------------------------------------------------
# 0. Fakes (OpenAI-shaped client for Groq/Gemini; the Anthropic fake is the
#    one test_llm_client_anthropic.py uses, rebuilt here in a few lines).
# ---------------------------------------------------------------------------

def _oa_response(text="ok", finish="stop"):
    usage = SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15,
                            completion_tokens_details=None)
    choice = SimpleNamespace(message=SimpleNamespace(content=text), finish_reason=finish)
    return SimpleNamespace(choices=[choice], usage=usage)


class _FakeOpenAIClient:
    """chat.completions.with_raw_response.create(**kw) (blocking) and
    chat.completions.create(**kw) (streaming); every call's kwargs are kept."""

    def __init__(self, text="ok"):
        self.text = text
        self.calls = []
        outer = self

        class _Raw:
            def __init__(self, response):
                self.headers = {}
                self._response = response

            def parse(self):
                return self._response

        class _WithRaw:
            @staticmethod
            def create(**kwargs):
                outer.calls.append(("blocking", kwargs))
                return _Raw(_oa_response(outer.text))

        class _Completions:
            with_raw_response = _WithRaw()

            @staticmethod
            def create(**kwargs):
                outer.calls.append(("stream", kwargs))
                delta = SimpleNamespace(content=outer.text)
                first = SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=None)], usage=None)
                last = SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=None),
                                                                finish_reason="stop")], usage=None)
                usage = SimpleNamespace(choices=[], usage=SimpleNamespace(
                    prompt_tokens=10, completion_tokens=5, total_tokens=15, completion_tokens_details=None))
                return iter([first, last, usage])

        self.chat = SimpleNamespace(completions=_Completions())

    @property
    def kwargs(self):
        return [kw for _kind, kw in self.calls]


def _anthropic_message(text="ok"):
    return SimpleNamespace(
        content=[SimpleNamespace(type="text", text=text)], stop_reason="end_turn",
        usage=SimpleNamespace(input_tokens=10, output_tokens=5, cache_creation_input_tokens=0,
                              cache_read_input_tokens=0, output_tokens_details=None))


class _FakeStream:
    def __init__(self, deltas, final):
        self._deltas, self._final = deltas, final

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    @property
    def text_stream(self):
        return iter(self._deltas)

    def get_final_message(self):
        return self._final


class _FakeAnthropicClient:
    def __init__(self, text="ok"):
        self.text = text
        self.create_calls = []
        self.stream_calls = []
        outer = self

        class _Messages:
            @staticmethod
            def create(**kwargs):
                outer.create_calls.append(kwargs)
                return _anthropic_message(outer.text)

            @staticmethod
            def stream(**kwargs):
                outer.stream_calls.append(kwargs)
                return _FakeStream([outer.text], _anthropic_message(outer.text))

        self.messages = _Messages()

    @property
    def kwargs(self):
        return self.create_calls + self.stream_calls


class _FakeBus:
    def __init__(self):
        self.store = {}

    def read(self, key, default=None):
        return self.store.get(key, default)

    def write(self, key, value, ex=None):
        self.store[key] = value


@pytest.fixture
def harness(monkeypatch):
    """Fake bus / emitter, an always-open ledger gate, and one fake client per
    provider handed out by the real getters' names."""
    bus = _FakeBus()
    monkeypatch.setattr(llm_client, "bus_read", bus.read)
    monkeypatch.setattr(llm_client, "bus_write", bus.write)
    monkeypatch.setattr(llm_client, "emit_event", lambda *a, **k: True)
    monkeypatch.setattr(llm_client.rate_ledger, "can_proceed", lambda *a, **k: (True, 0.0))
    # Background threads that sleep in a loop must keep the real sleep (see
    # the same note in test_llm_client_anthropic.py); nothing here sleeps.
    test_thread = threading.get_ident()
    real_sleep = time.sleep
    monkeypatch.setattr(llm_client.time, "sleep",
                        lambda secs: None if threading.get_ident() == test_thread else real_sleep(secs))

    clients = {"groq": _FakeOpenAIClient(), "gemini": _FakeOpenAIClient(),
               "anthropic": _FakeAnthropicClient()}
    for provider, getter in (("groq", "_get_groq"), ("gemini", "_get_gemini"),
                             ("anthropic", "_get_anthropic")):
        monkeypatch.setattr(llm_client, getter,
                            lambda key_env, timeout=None, _p=provider: clients[_p])
    return SimpleNamespace(clients=clients, bus=bus)


def _step(provider, **extra):
    step = {"provider": provider, "model": MODEL_IDS[provider], "key_env": f"TEST_KEY_{provider.upper()}"}
    step.update(extra)
    return step


def _generate(chain, **kwargs):
    return llm_client.generate_text("sys", "user", chain, agent_name="PV-08 Test Agent", **kwargs)


def _stream(chain, **kwargs):
    async def _run():
        return [c async for c in llm_client.stream_completion(
            "sys", "user", chain, agent_name="PV-08 Test Agent", **kwargs)]
    return asyncio.run(_run())


def _sent_effort(provider, kwargs):
    """The effort a request carried, in the provider's own parameter."""
    if provider == "anthropic":
        return kwargs["output_config"]["effort"]
    return kwargs.get("reasoning_effort")


# ---------------------------------------------------------------------------
# 1. Catalog helpers and tables.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("provider, model_id, key", [
    ("groq", GPT_OSS_120B, "gpt-oss-120b"),
    ("groq", GPT_OSS_20B, "gpt-oss-20b"),
    ("anthropic", HAIKU, "haiku-5-5"),
    ("gemini", GEMINI, "gemini-3-1-flash-lite"),
])
def test_model_key_for_known_models(provider, model_id, key):
    assert model_catalog.model_key_for(provider, model_id) == key


@pytest.mark.parametrize("provider, model_id", [
    ("groq", HAIKU), ("anthropic", GPT_OSS_120B), ("groq", "qwen/qwen3.6-27b"),
    ("mistral", "mistral-large"), ("groq", None), (None, GPT_OSS_120B), ("groq", ""),
])
def test_model_key_for_unknown_pairs_is_none_and_never_raises(provider, model_id):
    assert model_catalog.model_key_for(provider, model_id) is None


def test_effort_values_per_provider():
    assert model_catalog.effort_values("groq") == ("low", "medium", "high")
    assert model_catalog.effort_values("anthropic") == ("low", "medium", "high")
    assert model_catalog.effort_values("gemini") == ("minimal", "low", "medium", "high")
    for provider in ("cloudflare", "mistral", "openrouter", "", None, 3):
        assert model_catalog.effort_values(provider) == ()


def test_effort_values_are_exactly_what_effort_param_can_produce():
    for provider, table in model_catalog.EFFORT_PARAM.items():
        assert set(model_catalog.effort_values(provider)) == set(table.values())


def test_reasoning_headroom_is_the_guides_four_numbers_keyed_by_level():
    assert model_catalog.REASONING_HEADROOM == {"min": 0, "low": 512, "medium": 2048, "high": 6144}
    assert set(model_catalog.REASONING_HEADROOM) == set(model_catalog.EFFORT_LEVELS)


def test_reasoning_headroom_never_shrinks_as_the_level_rises():
    values = [model_catalog.reasoning_headroom(level) for level in model_catalog.EFFORT_LEVELS]
    assert values == sorted(values) and values[0] == 0


@pytest.mark.parametrize("level", ["extreme", None, 3, ["high"], ""])
def test_reasoning_headroom_is_zero_for_a_level_it_does_not_know(level):
    assert model_catalog.reasoning_headroom(level) == 0


@pytest.mark.parametrize("provider, value, level", [
    ("groq", "low", "min"), ("groq", "medium", "medium"), ("groq", "high", "high"),
    ("anthropic", "low", "min"), ("anthropic", "high", "high"),
    ("gemini", "minimal", "min"), ("gemini", "low", "low"), ("gemini", "medium", "medium"),
])
def test_level_for_value_is_the_lowest_level_that_maps_to_it(provider, value, level):
    assert model_catalog.level_for_value(provider, value) == level


@pytest.mark.parametrize("provider, value", [
    ("groq", "minimal"), ("groq", "none"), ("mistral", "low"), (None, "low"), ("groq", None), ("gemini", 3)])
def test_level_for_value_is_none_for_anything_it_does_not_know(provider, value):
    assert model_catalog.level_for_value(provider, value) is None


def test_the_largest_headroom_fits_inside_every_models_own_limit():
    for key, spec in model_catalog.MODELS.items():
        assert max(model_catalog.REASONING_HEADROOM.values()) < spec["max_output_tokens"], key


# ---------------------------------------------------------------------------
# 2. Resolution.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("provider", ["groq", "gemini", "anthropic"])
@pytest.mark.parametrize("mode", model_catalog.RUN_MODES)
@pytest.mark.parametrize("effort_class", model_catalog.EFFORT_CLASSES)
def test_a_class_step_gets_the_table_value_for_every_mode_and_class(provider, mode, effort_class):
    step = _step(provider, effort_class=effort_class)
    level = model_catalog.EFFORT_TABLE[mode][effort_class]
    expected = model_catalog.EFFORT_PARAM[provider][level]
    with rs.scope(None, mode):
        resolved = llm_client._step_with_effort(step, None)
    assert resolved["effort"] == expected
    assert expected in model_catalog.effort_values(provider)


def test_the_documented_corners_of_the_table():
    """The two values that differ between providers: min is "low" on Groq and
    Anthropic (they have no lower) and "minimal" on Gemini."""
    with rs.scope(None, "fast"):
        assert llm_client._step_with_effort(_step("groq", effort_class="light"), None)["effort"] == "low"
        assert llm_client._step_with_effort(_step("anthropic", effort_class="light"), None)["effort"] == "low"
        assert llm_client._step_with_effort(_step("gemini", effort_class="light"), None)["effort"] == "minimal"
    with rs.scope(None, "beast"):
        for provider in ("groq", "gemini", "anthropic"):
            assert llm_client._step_with_effort(_step(provider, effort_class="heavy"), None)["effort"] == "high"


def test_no_scope_means_the_auto_row():
    step = _step("groq", effort_class="heavy")
    assert llm_client._step_with_effort(step, None)["effort"] == \
        model_catalog.EFFORT_PARAM["groq"][model_catalog.EFFORT_TABLE["auto"]["heavy"]] == "medium"


def test_an_unknown_mode_falls_back_to_auto():
    step = _step("anthropic", effort_class="heavy")
    with rs.scope(None, "turbo"):
        assert llm_client._step_with_effort(step, None)["effort"] == "medium"


@pytest.mark.parametrize("provider", ["groq", "gemini", "anthropic"])
@pytest.mark.parametrize("mode", model_catalog.RUN_MODES)
def test_a_step_without_effort_class_counts_as_standard(provider, mode):
    """Chains built before PV-10 have no effort_class and use standard."""
    with rs.scope(None, mode):
        bare = llm_client._step_with_effort(_step(provider), None)
        standard = llm_client._step_with_effort(_step(provider, effort_class="standard"), None)
    assert bare["effort"] == standard["effort"]
    assert bare["effort_level"] == standard["effort_level"] == model_catalog.EFFORT_TABLE[mode]["standard"]


def test_an_explicit_valid_effort_wins_over_class_and_mode():
    with rs.scope(None, "beast"):
        resolved = llm_client._step_with_effort(_step("groq", effort_class="heavy", effort="low"), None)
        assert (resolved["effort"], resolved["effort_level"]) == ("low", "min")
        resolved = llm_client._step_with_effort(_step("gemini", effort="minimal"), None)
        assert (resolved["effort"], resolved["effort_level"]) == ("minimal", "min")
        resolved = llm_client._step_with_effort(_step("gemini", effort="low"), None)
        assert (resolved["effort"], resolved["effort_level"]) == ("low", "low")


@pytest.mark.parametrize("bad", ["min", "extreme", "", None, 3, ["high"]])
def test_an_invalid_explicit_effort_is_ignored(bad):
    with rs.scope(None, "beast"):
        resolved = llm_client._step_with_effort(_step("groq", effort_class="standard", effort=bad), None)
        assert resolved["effort"] == "high"
        assert llm_client._step_with_effort(_step("groq", effort=bad), None)["effort"] == "high"


def test_gemini_minimal_is_not_a_value_groq_or_anthropic_accept():
    with rs.scope(None, "beast"):
        for provider in ("groq", "anthropic"):
            resolved = llm_client._step_with_effort(_step(provider, effort="minimal"), None)
            assert resolved["effort"] == "high"          # the table's answer, not "minimal"


def test_a_model_outside_the_catalog_is_left_alone():
    step = {"provider": "groq", "model": "llama-3.3-70b-versatile", "key_env": "K", "effort_class": "heavy"}
    with rs.scope(None, "beast"):
        assert llm_client._step_with_effort(step, None) is step


@pytest.mark.parametrize("provider", ["mistral", "openrouter", "huggingface", "cloudflare"])
def test_providers_without_an_effort_parameter_are_left_alone(provider):
    step = {"provider": provider, "model": "m", "key_env": "K", "effort_class": "heavy"}
    with rs.scope(None, "beast"):
        assert llm_client._step_with_effort(step, None) is step


def test_qwen_on_groq_is_outside_the_scheme_even_with_an_explicit_effort():
    """qwen takes "none" (see _GROQ_REASONING_EFFORT_BY_MODEL), not low/medium/high."""
    qwen = {"provider": "groq", "model": "qwen/qwen3.6-27b", "key_env": "K", "effort": "high", "max_tokens": 1000}
    with rs.scope(None, "beast"):
        assert llm_client._step_with_effort(qwen, None) is qwen
    assert llm_client._max_tokens_for("groq", "qwen/qwen3.6-27b", qwen) == 1000


def test_an_unknown_effort_class_counts_as_standard():
    with rs.scope(None, "beast"):
        assert llm_client._step_with_effort(_step("groq", effort_class="enormous"), None)["effort"] == "high"
    with rs.scope(None, "fast"):
        assert llm_client._step_with_effort(_step("groq", effort_class="enormous"), None)["effort_level"] == "min"


def test_the_callers_step_and_chain_are_never_mutated():
    chain = [_step("groq", effort_class="heavy"), _step("anthropic", effort_class="heavy")]
    snapshot = [dict(s) for s in chain]
    with rs.scope(None, "beast"):
        first = [llm_client._step_with_effort(s, None) for s in chain]
    with rs.scope(None, "fast"):
        second = [llm_client._step_with_effort(s, None) for s in chain]
    assert chain == snapshot
    assert [s["effort"] for s in first] == ["high", "high"]
    assert [s["effort"] for s in second] == ["low", "low"]      # same chain, another mode


def test_a_real_catalog_chain_resolves_every_step():
    chain = model_catalog.slot_chain("work")
    assert all("effort_class" in step for step in chain)
    with rs.scope(None, "expert"):
        resolved = [llm_client._step_with_effort(s, None) for s in chain]
    for step in resolved:
        assert step["effort"] in model_catalog.effort_values(step["provider"])


def test_resolution_follows_the_session_binding_on_a_pool_thread():
    step = _step("groq", effort_class="heavy")
    with rs.scope("s-eff", "fast"):
        with ThreadPoolExecutor(max_workers=1) as pool:
            on_pool = pool.submit(llm_client._step_with_effort, step, "s-eff").result()
            no_id = pool.submit(llm_client._step_with_effort, step, None).result()
    assert on_pool["effort"] == "low"        # fast + heavy -> low
    assert no_id["effort"] == "medium"       # no way to find the run: auto + heavy -> medium


# ---------------------------------------------------------------------------
# 3. On the wire: blocking path.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("provider", ["groq", "gemini", "anthropic"])
@pytest.mark.parametrize("mode", model_catalog.RUN_MODES)
def test_blocking_request_carries_the_effort_for_the_run_mode(harness, provider, mode):
    chain = [_step(provider, effort_class="heavy")]
    with rs.scope(None, mode):
        assert _generate(chain) == "ok"
    sent = harness.clients[provider].kwargs[0]
    expected = model_catalog.EFFORT_PARAM[provider][model_catalog.EFFORT_TABLE[mode]["heavy"]]
    assert _sent_effort(provider, sent) == expected


def test_groq_gpt_oss_keeps_the_reasoning_text_out_of_the_payload(harness):
    with rs.scope(None, "beast"):
        _generate([_step("groq", effort_class="standard")])
    sent = harness.clients["groq"].kwargs[0]
    assert sent["reasoning_effort"] == "high"
    assert sent["include_reasoning"] is False


@pytest.mark.parametrize("provider", ["groq", "gemini", "anthropic"])
def test_a_step_without_effort_class_is_sent_the_standard_effort_of_the_mode(harness, provider):
    """The live-behaviour change of PV-08: gpt-oss is no longer fixed at low,
    and Gemini and Haiku calls now carry an explicit effort."""
    for mode in ("fast", "auto", "beast"):
        with rs.scope(None, mode):
            _generate([_step(provider)])
    sent = [_sent_effort(provider, kw) for kw in harness.clients[provider].kwargs]
    expected = [model_catalog.EFFORT_PARAM[provider][model_catalog.EFFORT_TABLE[m]["standard"]]
                for m in ("fast", "auto", "beast")]
    assert sent == expected


def test_a_groq_model_the_catalog_does_not_know_keeps_the_old_behaviour(harness):
    step = {"provider": "groq", "model": "openai/gpt-oss-safeguard-20b", "key_env": "K"}
    with rs.scope(None, "beast"):
        _generate([step])
    sent = harness.clients["groq"].kwargs[0]
    assert sent["reasoning_effort"] == "low"      # the legacy per-model table, untouched
    assert sent["include_reasoning"] is False


def test_gemini_never_gets_thinking_level_or_thinking_config(harness):
    """The two cannot be combined with reasoning_effort (Google's compatibility page)."""
    for mode in model_catalog.RUN_MODES:
        for effort_class in model_catalog.EFFORT_CLASSES:
            with rs.scope(None, mode):
                _generate([_step("gemini", effort_class=effort_class)])
                _stream([_step("gemini", effort_class=effort_class)])
    assert len(harness.clients["gemini"].kwargs) == 30
    for kwargs in harness.clients["gemini"].kwargs:
        assert "reasoning_effort" in kwargs
        for forbidden in ("thinking_level", "thinking_config", "thinking"):
            assert forbidden not in kwargs
            assert forbidden not in (kwargs.get("extra_body") or {})


def test_groq_gpt_oss_never_gets_reasoning_effort_none(harness):
    for mode in model_catalog.RUN_MODES:
        for effort_class in model_catalog.EFFORT_CLASSES:
            with rs.scope(None, mode):
                _generate([_step("groq", effort_class=effort_class)])
                _stream([_step("groq", effort_class=effort_class)])
    sent = {kw["reasoning_effort"] for kw in harness.clients["groq"].kwargs}
    assert sent <= {"low", "medium", "high"}


def test_a_fast_run_sends_groq_low_on_every_call(harness):
    chain = [_step("groq", effort_class=c) for c in ("light",)]
    with rs.scope(None, "fast"):
        for effort_class in model_catalog.EFFORT_CLASSES:
            _generate([_step("groq", effort_class=effort_class)])
        _stream(chain)
    assert [kw["reasoning_effort"] for kw in harness.clients["groq"].kwargs] == ["low"] * 4


def test_a_fast_run_sends_gemini_minimal_for_light_and_standard_roles(harness):
    with rs.scope(None, "fast"):
        _generate([_step("gemini", effort_class="light")])
        _generate([_step("gemini", effort_class="standard")])
        _generate([_step("gemini", effort_class="heavy")])
    assert [kw["reasoning_effort"] for kw in harness.clients["gemini"].kwargs] == ["minimal", "minimal", "low"]


def test_a_beast_run_sends_high_for_standard_and_heavy_and_medium_for_light(harness):
    with rs.scope(None, "beast"):
        for provider in ("groq", "gemini", "anthropic"):
            for effort_class in ("light", "standard", "heavy"):
                _generate([_step(provider, effort_class=effort_class)])
    for provider in ("groq", "gemini", "anthropic"):
        sent = [_sent_effort(provider, kw) for kw in harness.clients[provider].kwargs]
        assert sent == ["medium", "high", "high"]


def test_every_call_is_counted_per_mode_and_level_and_logged_at_debug(harness, caplog):
    rs.reset_counts()
    with caplog.at_level("DEBUG", logger="utils.llm_client.effort"):
        with rs.scope(None, "fast"):
            _generate([_step("groq", effort_class="light")])
            _generate([_step("gemini", effort_class="heavy")])
        with rs.scope(None, "beast"):
            _generate([_step("anthropic", effort_class="standard")])
    assert rs.effort_counts() == {"beast/high": 1, "fast/low": 1, "fast/min": 1}
    line = [r.getMessage() for r in caplog.records if "model=" + GEMINI in r.getMessage()][0]
    assert "mode=fast" in line and "class=heavy" in line and "level=low" in line
    rs.reset_counts()


def test_a_step_outside_the_scheme_is_not_counted(harness):
    rs.reset_counts()
    with rs.scope(None, "beast"):
        _generate([{"provider": "groq", "model": "openai/gpt-oss-safeguard-20b", "key_env": "K"}])
    assert rs.effort_counts() == {}


def test_no_scope_runs_a_catalog_step_at_the_auto_row(harness):
    _generate([_step("anthropic", effort_class="heavy")])
    assert harness.clients["anthropic"].kwargs[0]["output_config"] == {"effort": "medium"}


def test_an_explicit_effort_on_the_step_is_what_is_sent(harness):
    with rs.scope(None, "beast"):
        _generate([_step("gemini", effort="minimal")])
        _generate([_step("groq", effort="medium")])
    assert harness.clients["gemini"].kwargs[0]["reasoning_effort"] == "minimal"
    assert harness.clients["groq"].kwargs[0]["reasoning_effort"] == "medium"


def test_the_same_chain_object_follows_the_mode_of_each_call(harness):
    chain = [_step("anthropic", effort_class="standard")]
    snapshot = [dict(s) for s in chain]
    for mode in ("fast", "beast", "fast", "auto"):
        with rs.scope(None, mode):
            _generate(chain)
    sent = [kw["output_config"]["effort"] for kw in harness.clients["anthropic"].kwargs]
    assert sent == ["low", "high", "low", "low"]
    assert chain == snapshot


def test_a_fallback_step_gets_its_own_providers_value(harness):
    """fast + light: Gemini would send "minimal", Groq and Anthropic "low"."""
    chain = [_step("groq", effort_class="light"), _step("gemini", effort_class="light"),
             _step("anthropic", effort_class="light")]
    for step in chain:
        step["key_env"] = "UNSET"
    # Make the first two steps fail transiently so the walker moves on.
    from groq import APIStatusError
    import httpx

    def _boom(**kwargs):
        raise APIStatusError("overloaded", response=httpx.Response(
            503, request=httpx.Request("POST", "https://x")), body=None)

    harness.clients["groq"].chat.completions.with_raw_response.create = _boom
    harness.clients["gemini"].chat.completions.with_raw_response.create = _boom
    with rs.scope(None, "fast"):
        _generate(chain)
    assert harness.clients["anthropic"].kwargs[0]["output_config"] == {"effort": "low"}


def test_the_run_mode_reaches_a_worker_thread_through_the_session_id(harness):
    chain = [_step("anthropic", effort_class="heavy")]
    with rs.scope("pool-sess", "beast"):
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(_generate, chain, session_id="pool-sess").result()
            pool.submit(_generate, chain).result()       # carries no session id
    sent = [kw["output_config"]["effort"] for kw in harness.clients["anthropic"].kwargs]
    assert sent == ["high", "medium"]


def test_call_step_uses_the_effort_it_is_given_and_only_for_gpt_oss_and_gemini():
    client = _FakeOpenAIClient()
    llm_client._call_step(client, GPT_OSS_120B, "s", "u", max_tokens=50, provider="groq", reasoning_effort="high")
    assert client.kwargs[-1]["reasoning_effort"] == "high"
    llm_client._call_step(client, GPT_OSS_120B, "s", "u", max_tokens=50, provider="groq")
    assert client.kwargs[-1]["reasoning_effort"] == "low"                 # legacy value
    # qwen takes "none", not low/medium/high: an effort must not replace it.
    llm_client._call_step(client, "qwen/qwen3.6-27b", "s", "u", max_tokens=50, provider="groq",
                          reasoning_effort="high")
    assert client.kwargs[-1]["reasoning_effort"] == "none"
    llm_client._call_step(client, GEMINI, "s", "u", max_tokens=50, provider="gemini", reasoning_effort="minimal")
    assert client.kwargs[-1]["reasoning_effort"] == "minimal"
    llm_client._call_step(client, "mistral-large", "s", "u", max_tokens=50, provider="mistral",
                          reasoning_effort="high")
    assert "reasoning_effort" not in client.kwargs[-1]
    llm_client._call_step(client, "openrouter/free", "s", "u", max_tokens=50, provider="openrouter",
                          reasoning_effort="high")
    assert "reasoning_effort" not in client.kwargs[-1]


def test_a_catalog_request_has_no_parameter_the_providers_reject(harness):
    """Anthropic: no temperature/top_p/top_k/thinking (PV-02) in any mode."""
    for mode in model_catalog.RUN_MODES:
        with rs.scope(None, mode):
            _generate([_step("anthropic", effort_class="heavy")])
    for kwargs in harness.clients["anthropic"].kwargs:
        for name in ("temperature", "top_p", "top_k", "thinking"):
            assert name not in kwargs


# ---------------------------------------------------------------------------
# 3b. On the wire: streaming path.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("provider", ["groq", "gemini", "anthropic"])
@pytest.mark.parametrize("mode", ["fast", "auto", "beast"])
def test_streaming_request_carries_the_effort_for_the_run_mode(harness, provider, mode):
    chain = [_step(provider, effort_class="standard")]
    with rs.scope(None, mode):
        assert _stream(chain) == ["ok"]
    sent = harness.clients[provider].kwargs[0]
    expected = model_catalog.EFFORT_PARAM[provider][model_catalog.EFFORT_TABLE[mode]["standard"]]
    assert _sent_effort(provider, sent) == expected


def test_streaming_groq_also_keeps_reasoning_text_out(harness):
    with rs.scope(None, "expert"):
        _stream([_step("groq", effort_class="heavy")])
    sent = harness.clients["groq"].kwargs[0]
    assert (sent["reasoning_effort"], sent["include_reasoning"]) == ("high", False)


def test_a_streaming_step_without_effort_class_gets_the_standard_effort(harness):
    with rs.scope(None, "beast"):
        _stream([_step("groq")])
        _stream([_step("gemini")])
    for provider in ("groq", "gemini"):
        assert harness.clients[provider].kwargs[0]["reasoning_effort"] == "high"


def test_a_streaming_model_outside_the_scheme_sends_no_effort(harness):
    step = {"provider": "groq", "model": "openai/gpt-oss-safeguard-20b", "key_env": "K"}
    with rs.scope(None, "beast"):
        _stream([step])
    sent = harness.clients["groq"].kwargs[0]
    assert "reasoning_effort" not in sent and "include_reasoning" not in sent


def test_the_streaming_chain_is_not_mutated(harness):
    chain = [_step("groq", effort_class="heavy")]
    snapshot = [dict(s) for s in chain]
    with rs.scope(None, "beast"):
        _stream(chain)
    assert chain == snapshot


# ---------------------------------------------------------------------------
# 4. max_tokens headroom.
# ---------------------------------------------------------------------------

def _legacy_budget(provider, model, step):
    return llm_client._max_tokens_for(provider, model, step)


@pytest.mark.parametrize("provider", ["groq", "gemini"])
def test_a_step_without_effort_has_exactly_its_old_budget(provider):
    for step in ({}, {"max_tokens": 1000}, {"max_tokens": 70_000}):
        step = {**_step(provider), **step}
        explicit = step.get("max_tokens")
        if explicit:
            assert llm_client._max_tokens_for(provider, MODEL_IDS[provider], step) == explicit


@pytest.mark.parametrize("provider, effort, headroom", [
    ("groq", "low", 0), ("groq", "medium", 2048), ("groq", "high", 6144),
    ("gemini", "minimal", 0), ("gemini", "low", 512), ("gemini", "medium", 2048), ("gemini", "high", 6144),
])
def test_an_explicit_budget_gets_the_headroom_for_its_effort(provider, effort, headroom):
    step = {**_step(provider), "max_tokens": 2000, "effort": effort}
    assert llm_client._max_tokens_for(provider, MODEL_IDS[provider], step) == 2000 + headroom


@pytest.mark.parametrize("provider", ["groq", "gemini", "anthropic"])
@pytest.mark.parametrize("level", model_catalog.EFFORT_LEVELS)
def test_the_headroom_follows_the_level_not_the_providers_value(provider, level):
    """min and low are both "low" on Groq and Anthropic, with different headroom."""
    step = _step(provider, max_tokens=1000, effort_level=level,
                 effort=model_catalog.EFFORT_PARAM[provider][level])
    assert llm_client._max_tokens_for(provider, MODEL_IDS[provider], step) == \
        1000 + model_catalog.REASONING_HEADROOM[level]


def test_the_explicit_budget_is_capped_at_the_catalog_maximum():
    for provider, key, model_id in (("groq", "gpt-oss-120b", GPT_OSS_120B),
                                    ("gemini", "gemini-3-1-flash-lite", GEMINI),
                                    ("anthropic", "haiku-5-5", HAIKU)):
        cap = model_catalog.MODELS[key]["max_output_tokens"]
        step = {**_step(provider), "max_tokens": cap - 10, "effort": "high"}
        assert llm_client._max_tokens_for(provider, model_id, step) == cap


def test_the_default_budget_gets_the_headroom_but_never_passes_the_quota_cap():
    """Root Cause A: a default must not exceed the model's tpm minus the margin.
    The headroom is added BEFORE that cap, so the cap still wins."""
    base = llm_client._max_tokens_for("groq", GPT_OSS_120B, _step("groq"))
    high = llm_client._max_tokens_for("groq", GPT_OSS_120B, {**_step("groq"), "effort": "high"})
    tpm = llm_client.rate_ledger._tpm_limit_for("groq", GPT_OSS_120B)
    assert high >= base
    if tpm is not None:
        assert high <= max(1, tpm - llm_client._MAX_TOKENS_SAFETY_MARGIN)
    gemini_base = llm_client._max_tokens_for("gemini", GEMINI, _step("gemini"))
    gemini_high = llm_client._max_tokens_for("gemini", GEMINI, {**_step("gemini"), "effort": "high"})
    gemini_tpm = llm_client.rate_ledger._tpm_limit_for("gemini", GEMINI)
    if gemini_tpm is None:
        assert gemini_high == gemini_base + 6144
    else:
        assert gemini_base <= gemini_high <= max(1, gemini_tpm - llm_client._MAX_TOKENS_SAFETY_MARGIN)


def test_groq_min_and_gemini_minimal_cost_no_extra_budget():
    assert llm_client._max_tokens_for("groq", GPT_OSS_120B, {**_step("groq"), "effort": "low"}) == \
        llm_client._max_tokens_for("groq", GPT_OSS_120B, _step("groq"))
    assert llm_client._max_tokens_for("gemini", GEMINI, {**_step("gemini"), "effort": "minimal"}) == \
        llm_client._max_tokens_for("gemini", GEMINI, _step("gemini"))


def test_other_providers_ignore_an_effort_key_when_sizing_the_budget():
    step = {"provider": "mistral", "model": "m", "key_env": "K", "effort": "high", "max_tokens": 500}
    assert llm_client._max_tokens_for("mistral", "m", step) == 500


@pytest.mark.parametrize("provider", ["groq", "gemini", "anthropic"])
@pytest.mark.parametrize("mode", model_catalog.RUN_MODES)
def test_the_budget_on_the_wire_follows_the_resolved_level(harness, provider, mode):
    # 500 + the largest headroom stays under rate_ledger's per-minute clamp on
    # Groq's gpt-oss, which generate_text() applies after this budget is sized.
    chain = [_step(provider, effort_class="heavy", max_tokens=500)]
    with rs.scope(None, mode):
        _generate(chain)
    level = model_catalog.EFFORT_TABLE[mode]["heavy"]
    sent = harness.clients[provider].kwargs[0]["max_tokens"]
    assert sent == 500 + model_catalog.REASONING_HEADROOM[level]


def test_the_anthropic_budget_follows_the_level_on_both_paths(harness):
    chain = [_step("anthropic", effort_class="heavy")]
    with rs.scope(None, "beast"):
        _generate(chain)
        _stream(chain)
    assert harness.clients["anthropic"].create_calls[0]["max_tokens"] == llm_client.DEFAULT_MAX_TOKENS + 6144
    assert harness.clients["anthropic"].stream_calls[0]["max_tokens"] == llm_client.DEFAULT_MAX_TOKENS + 6144
    with rs.scope(None, "fast"):                    # fast + heavy = low
        _generate(chain)
    assert harness.clients["anthropic"].create_calls[1]["max_tokens"] == llm_client.DEFAULT_MAX_TOKENS + 512


def test_a_budget_on_the_wire_never_passes_the_models_limit(harness):
    cap = model_catalog.MODELS["haiku-5-5"]["max_output_tokens"]
    with rs.scope(None, "beast"):
        _generate([_step("anthropic", effort_class="heavy", max_tokens=cap - 100)])
    assert harness.clients["anthropic"].kwargs[0]["max_tokens"] == cap


def test_a_model_outside_the_scheme_keeps_its_budget_on_the_wire(harness):
    step = {"provider": "groq", "model": "openai/gpt-oss-safeguard-20b", "key_env": "K", "max_tokens": 1234}
    with rs.scope(None, "beast"):
        _generate([step])
    assert harness.clients["groq"].kwargs[0]["max_tokens"] == 1234


# ---------------------------------------------------------------------------
# 5. A matrix that cannot drift from the catalog.
# ---------------------------------------------------------------------------

def test_every_mode_class_model_cell_matches_the_catalog_functions():
    """The wiring must equal effort_value(effort_level(mode, class), model) for
    every combination, so a change to either table changes the wire."""
    for mode, effort_class, provider in itertools.product(
            model_catalog.RUN_MODES, model_catalog.EFFORT_CLASSES, ("groq", "gemini", "anthropic")):
        step = _step(provider, effort_class=effort_class)
        with rs.scope(None, mode):
            got = llm_client._step_with_effort(step, None)["effort"]
        level = model_catalog.effort_level(mode, effort_class)
        assert got == model_catalog.effort_value(level, KEY_OF[provider]), (mode, effort_class, provider)
