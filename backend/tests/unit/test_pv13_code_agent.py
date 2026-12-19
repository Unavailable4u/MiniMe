"""
tests/unit/test_pv13_code_agent.py -- PV-13 of the provider consolidation (the code agent on the catalog).

What PV-13 changed, and what is pinned here:

  * codeagent/providers.py builds the code agent's chain from the model catalog's `code` slot: every pool with a
    configured key is a step {"provider", "model", "pool", "key_env"}, in the slot's order (anthropic, groq 120b,
    gemini, then the groq 20b tail). With MINIME_USE_DEV_KEYS=1 a pool's only key is its DEV_* key.
  * `adapter_kind`, `build_adapter` (one adapter, or a ChainAdapter for a mixed chain), `effort_options`, and
    `AgentLoop._with_effort` (the caller's own provider_options win).
  * a step with a `pool` takes ONE lease from utils/key_balancer.py per request and gives it back ONCE with the right
    outcome (ok, rate_limited + Retry-After, auth, server_error, cancelled), on the key the balancer picked. A 429
    falls through to the next step WITHOUT sleeping; a busy or empty pool is given up before any request.
  * an injected client, a base_url, or a step with no pool never leases.

Everything is local: the HTTP fake of test_codeagent_adapter.py stands in for the provider, the balancer runs on a
fake clock (no test waits for real time), and no real key is read.
"""
import asyncio
import os
import types

import pytest

from codeagent import hello, loop as loop_module, providers
from codeagent.adapters import anthropic_native as an
from codeagent.adapters import openai_compat as oc
from codeagent.loop import AgentLoop, ModelChoice
from codeagent.model_adapter import (
    Message,
    ModelAdapterError,
    ModelRequest,
    TextDelta,
    Usage,
    collect,
)
from eo import model_catalog as catalog
from eo import run_settings
from tests.unit.test_codeagent_adapter import Error, FakeProvider, req, text_reply
from tests.unit.test_key_balancer import FakeClock, row
from utils import key_balancer as kb
from utils import llm_client
from utils.llm_errors import ErrorBucket

FAKE = "k" * 12


# ---- fixtures and helpers -------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    """No key variable of the catalog, from the shell or .env, and a balancer of this test's own."""
    monkeypatch.delenv(catalog.USE_DEV_KEYS_ENV, raising=False)
    for name in list(os.environ):
        if name.startswith(("PROD_", "DEV_")):
            monkeypatch.delenv(name, raising=False)
    kb.reset_balancer()
    kb.set_waiter(None)
    yield
    kb.reset_balancer()
    kb.set_waiter(None)


@pytest.fixture
def fake():
    f = FakeProvider()
    yield f
    f.close()


@pytest.fixture
def fake2():
    f = FakeProvider()
    yield f
    f.close()


def install_balancer(keys, *, wait_s=1.0, last_wait_s=1.0, **row_kw):
    """A balancer over fixed key names ({pool: [names]}) on a fake clock; installed as the process one."""
    clock = FakeClock()
    pools = {pool: row(**row_kw) for pool in keys}
    bal = kb.KeyBalancer(kb.Settings(target_fraction=1.0, acquire_wait_s=wait_s, acquire_wait_last_s=last_wait_s),
                         {"target_fraction": None, "pools": pools, "dev": {}},
                         clock=clock, wait=clock.wait,
                         keys_for_pool=lambda p: list(keys.get(p, [])), use_dev=lambda: False)
    kb.reset_balancer(bal)
    return bal, clock


def key_state(bal, pool, key_env):
    return bal.snapshot()["pools"][pool]["keys"][key_env]


def groq_factory(monkeypatch, servers, used=None):
    """llm_client._get_groq handing out clients bound to fake servers (key_env -> server), recording the key_env."""
    def factory(key_env, timeout=None):
        if used is not None:
            used.append(key_env)
        s = servers.get(key_env)
        return s.client() if s is not None else None
    monkeypatch.setattr(llm_client, "_get_groq", factory)


def groq_step(key_env, *, model="openai/gpt-oss-120b", pool="groq-120b"):
    return {"provider": "groq", "model": model, "pool": pool, "key_env": key_env}


def run(adapter, request=None):
    return asyncio.run(collect(adapter, request or req()))


def code_env(**names):
    return {name: FAKE for name in names}


# ---- the chain ------------------------------------------------------------------------------------

def test_the_chain_comes_from_the_code_slot_in_its_order():
    env = {"PROD_GROQ_20B_KEY_1": FAKE, "PROD_GEMINI_KEY_1": FAKE, "PROD_GROQ_120B_KEY_1": FAKE,
           "PROD_ANTHROPIC_KEY_1": FAKE}
    chain = providers.code_chain(env)
    slot = catalog.slot_chain("code")
    assert [(s["provider"], s["model"], s["pool"]) for s in chain] == [
        (s["provider"], s["model"], s["pool"]) for s in slot]
    assert [s["pool"] for s in chain] == ["anthropic", "groq-120b", "gemini", "groq-20b"]
    assert all(set(s) == {"provider", "model", "pool", "key_env"} for s in chain)
    assert FAKE not in repr(chain)


@pytest.mark.parametrize("name, expected", [
    ("PROD_ANTHROPIC_KEY_1", [("anthropic", "claude-haiku-5-5")]),
    ("PROD_GROQ_120B_KEY_1", [("groq", "openai/gpt-oss-120b")]),
    ("PROD_GEMINI_KEY_1", [("gemini", "gemini-3.1-flash-lite")]),
])
def test_a_chain_of_one_provider(name, expected):
    chain = providers.code_chain({name: FAKE})
    assert [(s["provider"], s["model"]) for s in chain] == expected
    assert chain[0]["key_env"] == name


def test_with_dev_keys_only_the_anthropic_dev_key_gives_an_anthropic_chain():
    env = {"MINIME_USE_DEV_KEYS": "1", "DEV_ANTHROPIC_API_KEY": FAKE, "PROD_GROQ_120B_KEY_1": FAKE}
    chain = providers.code_chain(env)
    assert [(s["provider"], s["key_env"]) for s in chain] == [("anthropic", "DEV_ANTHROPIC_API_KEY")]


def test_with_dev_keys_only_the_groq_dev_key_gives_the_two_groq_models():
    env = {"MINIME_USE_DEV_KEYS": "1", "DEV_GROQ_API_KEY": FAKE, "PROD_ANTHROPIC_KEY_1": FAKE}
    chain = providers.code_chain(env)
    assert [(s["provider"], s["pool"], s["key_env"]) for s in chain] == [
        ("groq", "groq-120b", "DEV_GROQ_API_KEY"), ("groq", "groq-20b", "DEV_GROQ_API_KEY")]


def test_the_dev_key_is_the_done_when_of_the_guide_the_agent_starts_on_it(monkeypatch):
    """The process environment, not a given mapping: hello.build_chain() with only DEV_ANTHROPIC_API_KEY set."""
    monkeypatch.setenv("MINIME_USE_DEV_KEYS", "1")
    monkeypatch.setenv("DEV_ANTHROPIC_API_KEY", FAKE)
    assert [s["provider"] for s in hello.build_chain()] == ["anthropic"]
    monkeypatch.delenv("DEV_ANTHROPIC_API_KEY")
    monkeypatch.setenv("DEV_GROQ_API_KEY", FAKE)
    assert {s["provider"] for s in hello.build_chain()} == {"groq"}


def test_the_chain_reads_the_mapping_it_is_given_not_the_process_environment(monkeypatch):
    monkeypatch.setenv("PROD_GEMINI_KEY_1", FAKE)
    assert providers.code_chain({}) == []
    assert [s["provider"] for s in providers.code_chain({"PROD_ANTHROPIC_KEY_1": FAKE})] == ["anthropic"]
    assert [s["provider"] for s in providers.code_chain()] == ["gemini"]


def test_the_model_override_replaces_only_the_first_model_and_needs_a_first_step():
    env = {"PROD_GROQ_120B_KEY_1": FAKE, "PROD_GEMINI_KEY_1": FAKE, "M2C_HELLO_MODEL": " custom/model "}
    chain = providers.code_chain(env)
    assert [s["model"] for s in chain] == ["custom/model", "gemini-3.1-flash-lite"]
    assert providers.code_chain({"M2C_HELLO_MODEL": "custom/model"}) == []


def test_default_chain_gives_every_step_a_standard_choice_with_its_pool():
    chain = loop_module.default_chain({"PROD_ANTHROPIC_KEY_1": FAKE, "PROD_GROQ_120B_KEY_2": FAKE})
    assert [(c.provider, c.quality_class, c.key_env, c.pool) for c in chain] == [
        ("anthropic", "standard", "PROD_ANTHROPIC_KEY_1", "anthropic"),
        ("groq", "standard", "PROD_GROQ_120B_KEY_2", "groq-120b")]


def test_the_missing_keys_message_names_one_key_per_family_and_no_value():
    assert providers.missing_keys_message() == "PROD_ANTHROPIC_KEY_1 / PROD_GROQ_120B_KEY_1 / PROD_GEMINI_KEY_1"


def test_pool_for_names_the_pool_of_a_catalog_model_and_none_for_another():
    assert providers.pool_for("groq", "openai/gpt-oss-20b") == "groq-20b"
    assert providers.pool_for("anthropic", "claude-haiku-5-5") == "anthropic"
    assert providers.pool_for("groq", "some/other-model") is None


# ---- adapter kind and build_adapter ---------------------------------------------------------------

@pytest.mark.parametrize("provider, kind", [("anthropic", "anthropic_native"), ("groq", "openai_compat"),
                                            ("gemini", "openai_compat")])
def test_adapter_kind_by_provider(provider, kind):
    assert providers.adapter_kind(provider) == kind


@pytest.mark.parametrize("provider", ["perplexity", "mistral", "", None, 7])
def test_adapter_kind_refuses_the_search_provider_and_unknown_ones(provider):
    with pytest.raises(ValueError):
        providers.adapter_kind(provider)


def test_build_adapter_of_an_empty_chain_is_none():
    assert providers.build_adapter([]) is None


def test_build_adapter_returns_the_one_class_for_a_chain_of_one_kind():
    only_groq = providers.build_adapter([groq_step("PROD_GROQ_120B_KEY_1"),
                                         groq_step("PROD_GROQ_20B_KEY_1", model="openai/gpt-oss-20b", pool="groq-20b")])
    assert isinstance(only_groq, oc.OpenAICompatAdapter) and len(only_groq.endpoints) == 2
    only_anthropic = providers.build_adapter([{"provider": "anthropic", "model": "claude-haiku-5-5",
                                               "pool": "anthropic", "key_env": "PROD_ANTHROPIC_KEY_1"}])
    assert isinstance(only_anthropic, an.AnthropicNativeAdapter)


def test_build_adapter_of_a_mixed_chain_is_a_chain_adapter_that_groups_consecutive_kinds():
    chain = providers.code_chain({"PROD_ANTHROPIC_KEY_1": FAKE, "PROD_GROQ_120B_KEY_1": FAKE,
                                  "PROD_GEMINI_KEY_1": FAKE})
    built = providers.build_adapter(chain)
    assert isinstance(built, providers.ChainAdapter)
    assert [type(a) for a in built.adapters] == [an.AnthropicNativeAdapter, oc.OpenAICompatAdapter]
    assert [len(a.endpoints) for a in built.adapters] == [1, 2]           # groq and gemini share one adapter
    assert all(ep.pool for a in built.adapters for ep in a.endpoints)


def test_the_loop_picks_the_adapter_by_provider_and_hands_it_the_pool():
    a = loop_module.default_adapter_factory(ModelChoice("anthropic", "claude-haiku-5-5", "standard",
                                                        "PROD_ANTHROPIC_KEY_1", pool="anthropic"))
    assert isinstance(a, an.AnthropicNativeAdapter) and a.endpoints[0].pool == "anthropic"
    g = loop_module.default_adapter_factory(ModelChoice("groq", "openai/gpt-oss-120b", "standard",
                                                        "PROD_GROQ_120B_KEY_1", pool="groq-120b"))
    assert isinstance(g, oc.OpenAICompatAdapter) and g.endpoints[0].pool == "groq-120b"
    unpooled = loop_module.default_adapter_factory(ModelChoice("groq", "m1", "standard", "KEY_A"))
    assert isinstance(unpooled, oc.OpenAICompatAdapter) and unpooled.endpoints[0].pool is None
    with pytest.raises(ValueError):                                       # not in the catalog: the old error stays
        loop_module.default_adapter_factory(ModelChoice("cloudflare", "m", "standard", "KEY_A"))


def test_a_chain_adapter_goes_on_after_a_failure_before_output_and_stops_after_output():
    class Failing:
        def __init__(self, err):
            self.err = err

        async def stream(self, request):
            raise self.err
            yield                                                         # pragma: no cover

    class Good:
        async def stream(self, request):
            yield TextDelta("ok")
            yield Usage(1, 0, 1)

    soft = ModelAdapterError(ErrorBucket.RATE_LIMIT_WINDOW, status_code=429)
    assert asyncio.run(collect(providers.ChainAdapter([Failing(soft), Good()]), req())).text == "ok"
    after_output = ModelAdapterError(ErrorBucket.TRANSIENT_NETWORK, emitted_output=True)
    with pytest.raises(ModelAdapterError):
        asyncio.run(collect(providers.ChainAdapter([Failing(after_output), Good()]), req()))
    bad = ModelAdapterError(ErrorBucket.MALFORMED_REQUEST, status_code=400)
    with pytest.raises(ModelAdapterError):
        asyncio.run(collect(providers.ChainAdapter([Failing(bad), Good()]), req()))
    with pytest.raises(ValueError):
        providers.ChainAdapter([])


# ---- effort ---------------------------------------------------------------------------------------

def _mode(monkeypatch, mode):
    monkeypatch.setattr(run_settings, "mode_for", lambda session_id=None: mode)


def test_effort_names_each_providers_own_parameter(monkeypatch):
    _mode(monkeypatch, "auto")                                            # the code slot is `heavy`: medium
    assert providers.effort_options("anthropic", "claude-haiku-5-5") == {"effort": "medium"}
    assert providers.effort_options("groq", "openai/gpt-oss-120b") == {"reasoning_effort": "medium"}
    assert providers.effort_options("groq", "openai/gpt-oss-20b") == {"reasoning_effort": "medium"}
    assert providers.effort_options("gemini", "gemini-3.1-flash-lite") == {"reasoning_effort": "medium"}


def test_effort_follows_the_run_mode(monkeypatch):
    _mode(monkeypatch, "beast")
    assert providers.effort_options("anthropic", "claude-haiku-5-5") == {"effort": "high"}
    _mode(monkeypatch, "fast")
    assert providers.effort_options("gemini", "gemini-3.1-flash-lite") == {"reasoning_effort": "low"}


def test_effort_is_empty_for_a_model_that_takes_none_or_is_unknown(monkeypatch):
    _mode(monkeypatch, "auto")
    assert providers.effort_options("groq", "qwen/qwen3-32b") == {}
    assert providers.effort_options("anthropic", "claude-unknown-9") == {}
    assert providers.effort_options("scripted", "model-strong") == {}
    assert providers.effort_options(None, None) == {}


def test_effort_never_raises(monkeypatch):
    def boom(session_id=None):
        raise RuntimeError("no run settings")
    monkeypatch.setattr(run_settings, "mode_for", boom)
    assert providers.effort_options("anthropic", "claude-haiku-5-5") == {}


def test_effort_uses_the_auto_row_when_no_run_mode_is_bound():
    assert providers.effort_options("anthropic", "claude-haiku-5-5", "run-not-bound") == {"effort": "medium"}


def test_the_loop_merges_the_effort_under_the_options_the_assembler_set(monkeypatch):
    _mode(monkeypatch, "auto")
    ctx = types.SimpleNamespace(run_id="run-pv13-0001")
    choice = ModelChoice("groq", "openai/gpt-oss-120b", "standard", pool="groq-120b")
    plain = ModelRequest(messages=(Message.user("hi"),))
    assert AgentLoop._with_effort(ctx, choice, plain).provider_options == {"reasoning_effort": "medium"}
    own = ModelRequest(messages=(Message.user("hi"),),
                       provider_options={"reasoning_effort": "high", "other": 1})
    assert AgentLoop._with_effort(ctx, choice, own).provider_options == {"reasoning_effort": "high", "other": 1}
    assert plain.provider_options is None                                 # the request itself is not changed


def test_the_loop_leaves_a_request_alone_for_a_model_without_effort():
    ctx = types.SimpleNamespace(run_id="run-pv13-0002")
    request = ModelRequest(messages=(Message.user("hi"),))
    assert AgentLoop._with_effort(ctx, ModelChoice("scripted", "m", "standard"), request) is request


# ---- leases: one per request, released once with the right outcome --------------------------------

def test_a_leasable_endpoint_needs_a_pool_and_no_injected_client_or_base_url():
    assert oc.Endpoint("groq", "m", "K", pool="groq-120b").leasable
    assert not oc.Endpoint("groq", "m", "K").leasable
    assert not oc.Endpoint("groq", "m", "K", pool="groq-120b", client=object()).leasable
    assert not oc.Endpoint("groq", "m", "K", pool="groq-120b", base_url="http://127.0.0.1:1/v1").leasable
    assert oc.Endpoint("groq", "m", "K", pool="groq-120b").for_key("K2").key_env == "K2"


def test_one_lease_is_taken_and_released_once_with_ok_and_the_actual_tokens(monkeypatch, fake):
    bal, clock = install_balancer({"groq-120b": ["PROD_GROQ_120B_KEY_11"]})
    monkeypatch.setenv("PROD_GROQ_120B_KEY_11", FAKE)
    used = []
    groq_factory(monkeypatch, {"PROD_GROQ_120B_KEY_11": fake}, used)
    fake.push(text_reply("hello", prompt=123, completion=45))
    adapter = oc.OpenAICompatAdapter.from_chain([groq_step("PROD_GROQ_120B_KEY_11")])
    assert run(adapter).text == "hello"
    state = key_state(bal, "groq-120b", "PROD_GROQ_120B_KEY_11")
    assert used == ["PROD_GROQ_120B_KEY_11"]
    assert state["granted"] == 1 and state["in_flight"] == 0              # taken once, given back
    assert state["tokens_60s"] == 123 + 45                                # the estimate was replaced by the actual
    assert state["rate_limited_count"] == 0 and not state["blocked"] and not state["unhealthy"]
    assert clock.waits == []


def test_the_client_is_built_for_the_key_the_balancer_picked_not_the_hint(monkeypatch, fake, fake2):
    keys = ["PROD_GROQ_120B_KEY_21", "PROD_GROQ_120B_KEY_22"]
    bal, _ = install_balancer({"groq-120b": keys}, initial_concurrency=1, max_concurrency=1)
    for k in keys:
        monkeypatch.setenv(k, FAKE)
    used = []
    groq_factory(monkeypatch, {keys[0]: fake, keys[1]: fake2}, used)
    held = bal.acquire("groq-120b", (1, 1), preferred=keys[0])            # the hinted key is busy
    assert held.key_env == keys[0]
    fake2.push(text_reply("from the free key"))
    adapter = oc.OpenAICompatAdapter.from_chain([groq_step(keys[0])])     # the hint says key 21
    assert run(adapter).text == "from the free key"
    assert used == [keys[1]] and fake.requests == []
    bal.release(held)


def test_a_429_is_released_as_rate_limited_with_its_retry_after_and_falls_through_without_sleeping(
        monkeypatch, fake, fake2):
    bal, clock = install_balancer({"groq-120b": ["PROD_GROQ_120B_KEY_31"], "groq-20b": ["PROD_GROQ_20B_KEY_31"]})
    monkeypatch.setenv("PROD_GROQ_120B_KEY_31", FAKE)
    monkeypatch.setenv("PROD_GROQ_20B_KEY_31", FAKE)
    groq_factory(monkeypatch, {"PROD_GROQ_120B_KEY_31": fake, "PROD_GROQ_20B_KEY_31": fake2})
    fake.push(Error(429, {"error": {"message": "slow down"}}, headers={"Retry-After": "7"}))
    fake2.push(text_reply("from the next provider"))
    adapter = oc.OpenAICompatAdapter.from_chain([
        groq_step("PROD_GROQ_120B_KEY_31"),
        groq_step("PROD_GROQ_20B_KEY_31", model="openai/gpt-oss-20b", pool="groq-20b")])
    assert run(adapter).text == "from the next provider"
    first = key_state(bal, "groq-120b", "PROD_GROQ_120B_KEY_31")
    assert first["rate_limited_count"] == 1 and first["blocked"] and first["in_flight"] == 0
    assert 5.0 <= first["blocked_for_s"] <= 7.0                           # Retry-After 7, as the provider sent it
    assert first["tokens_60s"] == 0                                       # a refused call used no tokens
    second = key_state(bal, "groq-20b", "PROD_GROQ_20B_KEY_31")
    assert second["granted"] == 1 and second["in_flight"] == 0
    assert len(fake.requests) == 1 and len(fake2.requests) == 1
    assert clock.waits == [] and clock.t == 1000.0                        # nothing slept, no fake time passed


@pytest.mark.parametrize("status", [401, 402, 403])
def test_an_auth_or_billing_failure_marks_the_key_unhealthy(monkeypatch, fake, status):
    pool_key = f"PROD_GROQ_120B_KEY_{status}"
    bal, _ = install_balancer({"groq-120b": [pool_key]})
    monkeypatch.setenv(pool_key, FAKE)
    groq_factory(monkeypatch, {pool_key: fake})
    fake.push(Error(status, {"error": {"message": "no"}}))
    adapter = oc.OpenAICompatAdapter.from_chain([groq_step(pool_key)])
    with pytest.raises(ModelAdapterError):
        run(adapter)
    state = key_state(bal, "groq-120b", pool_key)
    assert state["unhealthy"] and state["in_flight"] == 0 and state["granted"] == 1


def test_a_5xx_is_released_as_a_server_error_and_the_key_stays_usable(monkeypatch, fake):
    bal, _ = install_balancer({"groq-120b": ["PROD_GROQ_120B_KEY_51"]})
    monkeypatch.setenv("PROD_GROQ_120B_KEY_51", FAKE)
    groq_factory(monkeypatch, {"PROD_GROQ_120B_KEY_51": fake})
    fake.push(Error(503, {"error": {"message": "overloaded"}}))
    adapter = oc.OpenAICompatAdapter.from_chain([groq_step("PROD_GROQ_120B_KEY_51")])
    with pytest.raises(ModelAdapterError) as info:
        run(adapter)
    assert info.value.status_code == 503
    state = key_state(bal, "groq-120b", "PROD_GROQ_120B_KEY_51")
    assert state["in_flight"] == 0 and not state["unhealthy"] and not state["blocked"]


@pytest.mark.parametrize("status, outcome", [(429, "rate_limited"), (401, "auth"), (403, "auth"), (402, "billing"),
                                             (500, "server_error"), (503, "server_error"), (400, "ok")])
def test_lease_outcome_by_status(status, outcome):
    bucket = {429: ErrorBucket.RATE_LIMIT_WINDOW, 401: ErrorBucket.PERMANENT_AUTH, 403: ErrorBucket.PERMANENT_AUTH,
              400: ErrorBucket.MALFORMED_REQUEST}.get(status, ErrorBucket.TRANSIENT_NETWORK)
    assert oc.lease_outcome(ModelAdapterError(bucket, status_code=status)) == outcome


def test_a_failure_with_no_status_is_a_timeout_and_other_failures_are_ok_for_the_key():
    assert oc.lease_outcome(ModelAdapterError(ErrorBucket.TRANSIENT_NETWORK)) == "timeout"
    assert oc.lease_outcome(ModelAdapterError(ErrorBucket.CONTEXT_LENGTH_EXCEEDED)) == "ok"


class StubAdapter:
    """What stream_leased needs of an adapter: `_stream_one(endpoint, client, request)`. Records the key used."""

    def __init__(self, script):
        self.script, self.used = list(script), []

    async def _stream_one(self, ep, client, request):
        self.used.append(ep.key_env)
        for item in self.script:
            if isinstance(item, BaseException):
                raise item
            yield item


def anthropic_endpoint(monkeypatch, key_env="PROD_ANTHROPIC_KEY_61"):
    monkeypatch.setenv(key_env, FAKE)
    monkeypatch.setattr(llm_client, "_get_anthropic", lambda k, timeout=None: object())
    return an.AnthropicEndpoint("anthropic", "claude-haiku-5-5", key_env, None, pool="anthropic")


def test_an_early_close_releases_the_lease_once_as_cancelled(monkeypatch):
    bal, _ = install_balancer({"anthropic": ["PROD_ANTHROPIC_KEY_61"]})
    ep = anthropic_endpoint(monkeypatch)
    adapter = StubAdapter([TextDelta("a"), TextDelta("b"), Usage(5, 0, 2)])

    async def scenario():
        gen = oc.stream_leased(adapter, ep, req())
        first = await gen.__anext__()                                    # the lease is held while it streams
        assert isinstance(first, TextDelta)
        assert key_state(bal, "anthropic", "PROD_ANTHROPIC_KEY_61")["in_flight"] == 1
        await gen.aclose()

    asyncio.run(scenario())
    state = key_state(bal, "anthropic", "PROD_ANTHROPIC_KEY_61")
    assert state["in_flight"] == 0 and state["granted"] == 1
    assert state["tokens_60s"] > 0                                        # no actual figure: the estimate stands


def test_a_cancelled_task_gives_its_lease_back(monkeypatch):
    bal, _ = install_balancer({"anthropic": ["PROD_ANTHROPIC_KEY_62"]})
    ep = anthropic_endpoint(monkeypatch, "PROD_ANTHROPIC_KEY_62")

    class Hanging(StubAdapter):
        async def _stream_one(self, ep, client, request):
            yield TextDelta("a")
            await asyncio.sleep(3600)

    async def scenario():
        async def consume():
            async for _ in oc.stream_leased(Hanging([]), ep, req()):
                pass
        task = asyncio.ensure_future(consume())
        for _ in range(50):
            await asyncio.sleep(0.01)
            if key_state(bal, "anthropic", "PROD_ANTHROPIC_KEY_62")["in_flight"] == 1:
                break
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert key_state(bal, "anthropic", "PROD_ANTHROPIC_KEY_62")["in_flight"] == 0


class _Wrap:
    """A one-endpoint adapter around stream_leased, for `collect`."""

    def __init__(self, inner, ep):
        self.inner, self.ep = inner, ep

    async def stream(self, request):
        async for ev in oc.stream_leased(self.inner, self.ep, request, last=True):
            yield ev


def test_an_adapter_bug_still_releases_the_lease(monkeypatch):
    bal, _ = install_balancer({"anthropic": ["PROD_ANTHROPIC_KEY_63"]})
    ep = anthropic_endpoint(monkeypatch, "PROD_ANTHROPIC_KEY_63")
    with pytest.raises(KeyError):
        run(_Wrap(StubAdapter([KeyError("bug")]), ep))
    assert key_state(bal, "anthropic", "PROD_ANTHROPIC_KEY_63")["in_flight"] == 0


def test_the_native_anthropic_adapter_leases_through_the_same_helper(monkeypatch):
    bal, _ = install_balancer({"anthropic": ["PROD_ANTHROPIC_KEY_64"]})
    monkeypatch.setenv("PROD_ANTHROPIC_KEY_64", FAKE)
    monkeypatch.setattr(llm_client, "_get_anthropic", lambda k, timeout=None: object())
    used = []

    async def one(self, ep, client, request):
        used.append(ep.key_env)
        yield TextDelta("native")
        yield Usage(9, 0, 3)

    monkeypatch.setattr(an.AnthropicNativeAdapter, "_stream_one", one)
    adapter = an.AnthropicNativeAdapter.from_chain([{"provider": "anthropic", "model": "claude-haiku-5-5",
                                                     "pool": "anthropic", "key_env": "PROD_ANTHROPIC_KEY_64"}])
    assert adapter.endpoints[0].leasable
    assert run(adapter).text == "native"
    state = key_state(bal, "anthropic", "PROD_ANTHROPIC_KEY_64")
    assert used == ["PROD_ANTHROPIC_KEY_64"] and state["granted"] == 1 and state["in_flight"] == 0
    assert state["tokens_60s"] == 9 + 3


# ---- a busy or empty pool moves on ----------------------------------------------------------------

def test_a_busy_pool_is_given_up_before_any_request_and_the_next_step_answers(monkeypatch, fake, fake2):
    bal, clock = install_balancer({"groq-120b": ["PROD_GROQ_120B_KEY_71"], "groq-20b": ["PROD_GROQ_20B_KEY_71"]},
                                  initial_concurrency=1, max_concurrency=1)
    monkeypatch.setenv("PROD_GROQ_120B_KEY_71", FAKE)
    monkeypatch.setenv("PROD_GROQ_20B_KEY_71", FAKE)
    groq_factory(monkeypatch, {"PROD_GROQ_120B_KEY_71": fake, "PROD_GROQ_20B_KEY_71": fake2})
    held = bal.acquire("groq-120b", (1, 1))                               # the only key of the first pool is taken
    fake2.push(text_reply("second"))
    adapter = oc.OpenAICompatAdapter.from_chain([
        groq_step("PROD_GROQ_120B_KEY_71"),
        groq_step("PROD_GROQ_20B_KEY_71", model="openai/gpt-oss-20b", pool="groq-20b")])
    assert run(adapter).text == "second"
    assert fake.requests == []                                            # nothing was asked of the busy pool
    assert max(clock.waits) <= 1.0 and sum(clock.waits) <= 1.0 + 1e-6     # the wait budget, never more
    assert bal.snapshot()["pools"]["groq-120b"]["totals"]["pool_busy_count"] == 1
    bal.release(held)


def test_a_busy_last_pool_is_pool_busy_with_no_output_so_the_loop_can_move_on(monkeypatch, fake):
    bal, _ = install_balancer({"groq-120b": ["PROD_GROQ_120B_KEY_72"]}, initial_concurrency=1, max_concurrency=1)
    monkeypatch.setenv("PROD_GROQ_120B_KEY_72", FAKE)
    groq_factory(monkeypatch, {"PROD_GROQ_120B_KEY_72": fake})
    held = bal.acquire("groq-120b", (1, 1))
    adapter = oc.OpenAICompatAdapter.from_chain([groq_step("PROD_GROQ_120B_KEY_72")])
    with pytest.raises(ModelAdapterError) as info:
        run(adapter)
    err = info.value
    assert err.code == "pool_busy" and err.bucket is ErrorBucket.RATE_LIMIT_WINDOW
    assert err.emitted_output is False and err.provider == "groq" and err.model == "openai/gpt-oss-120b"
    assert fake.requests == []
    bal.release(held)


def test_a_pool_with_no_key_is_pool_busy_too_and_the_chain_goes_on(monkeypatch, fake):
    install_balancer({"groq-120b": [], "groq-20b": ["PROD_GROQ_20B_KEY_73"]})
    monkeypatch.setenv("PROD_GROQ_20B_KEY_73", FAKE)
    groq_factory(monkeypatch, {"PROD_GROQ_20B_KEY_73": fake})
    fake.push(text_reply("the tail"))
    adapter = oc.OpenAICompatAdapter.from_chain([
        groq_step("PROD_GROQ_120B_KEY_1"),
        groq_step("PROD_GROQ_20B_KEY_73", model="openai/gpt-oss-20b", pool="groq-20b")])
    assert run(adapter).text == "the tail"
    only = oc.OpenAICompatAdapter.from_chain([groq_step("PROD_GROQ_120B_KEY_1")])
    with pytest.raises(ModelAdapterError) as info:
        run(only)
    assert info.value.code == "pool_busy"


def test_the_last_endpoint_waits_up_to_the_last_budget_and_the_others_the_normal_one(monkeypatch):
    bal, _ = install_balancer({"groq-120b": ["PROD_GROQ_120B_KEY_74"], "groq-20b": ["PROD_GROQ_20B_KEY_74"]},
                              wait_s=0.5, last_wait_s=3.0, initial_concurrency=1, max_concurrency=1)
    monkeypatch.setenv("PROD_GROQ_120B_KEY_74", FAKE)
    monkeypatch.setenv("PROD_GROQ_20B_KEY_74", FAKE)
    waits = []
    real = bal.acquire

    def spy(pool, est, *, preferred=None, session_id=None, max_wait_s=4.0):
        waits.append((pool, max_wait_s))
        return real(pool, est, preferred=preferred, session_id=session_id, max_wait_s=max_wait_s)

    monkeypatch.setattr(bal, "acquire", spy)
    held = [real("groq-120b", (1, 1)), real("groq-20b", (1, 1))]
    adapter = oc.OpenAICompatAdapter.from_chain([
        groq_step("PROD_GROQ_120B_KEY_74"),
        groq_step("PROD_GROQ_20B_KEY_74", model="openai/gpt-oss-20b", pool="groq-20b")])
    with pytest.raises(ModelAdapterError):
        run(adapter)
    assert waits == [("groq-120b", 0.5), ("groq-20b", 3.0)]
    for lease in held:
        bal.release(lease)


def test_the_token_estimate_counts_characters_over_four_and_uses_max_tokens_for_the_output():
    request = ModelRequest(messages=(Message.user("x" * 400),), max_tokens=1000)
    assert oc.estimate_tokens(request) == (100, 1000)
    assert oc.estimate_tokens(ModelRequest(messages=(Message.user("hi"),))) == (1, 4096)


# ---- no lease where the key is fixed --------------------------------------------------------------

def _no_balancer(monkeypatch):
    def boom(*a, **kw):
        raise AssertionError("a fixed-key endpoint must not take a lease")
    monkeypatch.setattr(kb, "acquire", boom)


def test_an_injected_client_never_leases(monkeypatch, fake):
    _no_balancer(monkeypatch)
    fake.push(text_reply("direct"))
    adapter = oc.OpenAICompatAdapter([oc.Endpoint("groq", "m", "KEY_A", pool="groq-120b", client=fake.client())])
    assert run(adapter).text == "direct"


def test_a_base_url_endpoint_never_leases(monkeypatch, fake):
    _no_balancer(monkeypatch)
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "127.0.0.1,localhost")
    fake.push(text_reply("by url"))
    adapter = oc.OpenAICompatAdapter([oc.Endpoint("groq", "m", None, pool="groq-120b", base_url=fake.base_url)])
    assert run(adapter).text == "by url"


def test_a_step_without_a_pool_never_leases_and_keeps_the_old_behaviour(monkeypatch, fake):
    _no_balancer(monkeypatch)
    groq_factory(monkeypatch, {"KEY_B": fake})
    fake.push(text_reply("from B"))
    adapter = oc.OpenAICompatAdapter.from_chain([{"provider": "groq", "model": "m1", "key_env": "KEY_A"},
                                                 {"provider": "groq", "model": "m1", "key_env": "KEY_B"}])
    assert run(adapter).text == "from B"                                 # KEY_A has no key and is skipped, as before


# ---- hygiene --------------------------------------------------------------------------------------

def test_the_new_module_names_no_retired_key():
    import pathlib
    text = pathlib.Path(providers.__file__).read_text(encoding="utf-8")
    for retired in ("MISTRAL_API_KEY", "OPENROUTER_API_KEY", "CEREBRAS_API_KEY"):
        assert retired not in text


def test_hello_no_longer_has_a_private_provider_list():
    assert not hasattr(hello, "_PROVIDERS") and not hasattr(hello, "_MAX_KEY_SUFFIX")
