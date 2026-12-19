"""
tests/integration/test_retry_policy_regression.py -- PV-14 (provider
consolidation guide, section 4.2). Replaces test_openrouter_regression.py (OR-6),
which drove the old per-key cooldown / sleep engine through an OpenRouter
client that no longer exists.

It runs the REAL utils/llm_client.py engine (_run_chain_step(),
_handle_transient_error(), classify_error(), the key balancer) and fakes only
the provider client at the edge (_get_groq) plus two clocks: the balancer
runs on a fake clock whose waits advance instantly, and the engine's own
_interruptible_sleep() (used for the 5xx backoff) is replaced by a recorder.
Nothing here waits for real time and no key VALUE is used anywhere: the keys
are variables named PROD_GROQ_120B_KEY_n holding the placeholder "x".

What is pinned, per error:

  * success                 usage is booked under the key NAME; the lease is released
  * 401 / 403, billing      key out of rotation; another key of the pool, else the next step
  * 429 with a free key     retry at once on that key, no wait
  * 429, short Retry-After  one bounded wait inside the balancer, then the same key again
  * 429, long Retry-After   next step at once, no wait
  * 429, zero quota         next step at once, even with another free key
  * 5xx / connection        1 s, then 2 s, then the next step (3 attempts)
  * 400 malformed           raised, never passed on; the key stays healthy
  * context length / 413    prompt shrunk, same step, key stays healthy
  * no key / pool busy      the step is skipped
  * shutdown during a wait  ShutdownRequested, not ChainExhaustedError
  * the lease is released BEFORE any backoff sleep
"""
import os
import threading
from datetime import date
from types import SimpleNamespace

import httpx
import pytest

from utils import key_balancer as kb
from utils import llm_client
from utils.llm_client import ChainExhaustedError, OpenAIAPIStatusError

TODAY = date.today().isoformat()

KEY1 = "PROD_GROQ_120B_KEY_1"
KEY2 = "PROD_GROQ_120B_KEY_2"
KEY20 = "PROD_GROQ_20B_KEY_1"
MODEL_120 = "openai/gpt-oss-120b"
MODEL_20 = "openai/gpt-oss-20b"


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class _FakeBus:
    def __init__(self):
        self.store = {}

    def read(self, key, default=None):
        return self.store.get(key, default)

    def write(self, key, value, ex=None):
        self.store[key] = value


class _FakeClock:
    def __init__(self, t=1000.0):
        self.t = t
        self.waits = []
        self._lock = threading.Lock()

    def __call__(self):
        return self.t

    def wait(self, seconds, session_id=None):
        with self._lock:
            self.waits.append(seconds)
            self.t += seconds


class _FakeProviderError(OpenAIAPIStatusError):
    """A real OpenAIAPIStatusError (so it is in llm_client._TRANSIENT_ERRORS)
    built without an httpx response; it carries what classify_error() and the
    Retry-After readers look at, so classification is the real thing."""

    def __init__(self, message, status_code=None, body_text="", headers=None):
        Exception.__init__(self, message)
        self.status_code = status_code
        self.body = body_text
        self.response = SimpleNamespace(status_code=status_code, headers=headers) if headers else None


class _FakeUsage:
    def __init__(self, total_tokens):
        self.total_tokens = total_tokens


class _FakeChoice:
    def __init__(self, content, finish_reason):
        self.message = type("M", (), {"content": content})
        self.finish_reason = finish_reason


class _FakeChatResponse:
    def __init__(self, content, total_tokens, finish_reason):
        self.choices = [_FakeChoice(content, finish_reason)]
        self.usage = _FakeUsage(total_tokens)


class _FakeRawResponse:
    def __init__(self, parsed):
        self._parsed = parsed
        self.headers = {}

    def parse(self):
        return self._parsed


class _ScriptedClient:
    """Stands in for the SDK client _call_step() drives:
    client.chat.completions.with_raw_response.create(**kwargs). `script` is
    consumed one item per call: an exception (raised) or a
    (content, finish_reason, total_tokens) tuple (returned)."""

    def __init__(self, script):
        self._script = list(script)
        self.call_count = 0
        self.prompts = []
        outer = self

        class _WithRaw:
            @staticmethod
            def create(**kwargs):
                outer.call_count += 1
                outer.prompts.append(kwargs["messages"][-1]["content"])
                if not outer._script:
                    raise AssertionError(
                        f"scripted client ran out of responses on call #{outer.call_count}: "
                        f"the engine made more attempts than the test scripted")
                item = outer._script.pop(0)
                if isinstance(item, BaseException):
                    raise item
                content, finish_reason, total_tokens = item
                return _FakeRawResponse(_FakeChatResponse(content, total_tokens, finish_reason))

        class _Completions:
            with_raw_response = _WithRaw()

        class _Chat:
            completions = _Completions()

        self.chat = _Chat()


@pytest.fixture
def harness(monkeypatch):
    for name in list(os.environ):
        if name.startswith(("PROD_", "DEV_")) or name in {
                "MINIME_USE_DEV_KEYS", "LLM_TARGET_FRACTION", "LLM_ACQUIRE_WAIT_S",
                "LLM_ACQUIRE_WAIT_LAST_S", "LLM_RETRY_AFTER_MAX_S", "LLM_PROCESS_SHARE"}:
            monkeypatch.delenv(name)

    bus = _FakeBus()
    monkeypatch.setattr(llm_client, "bus_read", bus.read)
    monkeypatch.setattr(llm_client, "bus_write", bus.write)
    monkeypatch.setattr(llm_client, "emit_event", lambda *a, **k: True)

    clock = _FakeClock()
    balancer = kb.KeyBalancer(kb.Settings(), clock=clock, wait=clock.wait)
    kb.reset_balancer(balancer)

    sleeps = []        # backoff sleeps the engine asked for, with the lease count at that moment
    in_flight_at_sleep = []

    def fake_sleep(seconds, session_id=None):
        sleeps.append(seconds)
        pool = balancer.snapshot()["pools"]["groq-120b"]["totals"]
        in_flight_at_sleep.append(pool["in_flight"])

    monkeypatch.setattr(llm_client, "_interruptible_sleep", fake_sleep)
    monkeypatch.setattr(llm_client.random, "uniform", lambda a, b: 0.0)   # jitter off: exact delays

    clients = {}

    def make_client(key_env, script):
        monkeypatch.setenv(key_env, "x")
        clients[key_env] = _ScriptedClient(script)
        return clients[key_env]

    monkeypatch.setattr(llm_client, "_get_groq", lambda key_env, timeout=None: clients.get(key_env))
    yield SimpleNamespace(bus=bus, clock=clock, balancer=balancer, sleeps=sleeps,
                          in_flight_at_sleep=in_flight_at_sleep, make_client=make_client)
    kb.reset_balancer()


def _step(key_env=KEY1, model=MODEL_120):
    return {"provider": "groq", "model": model, "key_env": key_env}


def _run(chain, content="user content"):
    return llm_client.generate_text("system prompt", content, chain, agent_name="PV-14 Test Agent")


def _key(harness, name, pool="groq-120b"):
    return harness.balancer.snapshot()["pools"][pool]["keys"][name]


# ---------------------------------------------------------------------------
# 1. Success
# ---------------------------------------------------------------------------

def test_success_books_usage_under_the_key_name_and_releases_the_lease(harness):
    harness.make_client(KEY1, [("hello", "stop", 123)])

    assert _run([_step()]) == "hello"

    record = harness.bus.store[f"usage:groq:{KEY1}:{TODAY}"]
    assert record["requests"] == 1 and record["tokens"] == 123 and record["model"] == MODEL_120
    assert _key(harness, KEY1)["in_flight"] == 0
    assert not harness.sleeps and not harness.clock.waits


# ---------------------------------------------------------------------------
# 2. Auth and billing
# ---------------------------------------------------------------------------

def test_a_401_takes_the_key_out_of_rotation_and_hops_to_the_next_key(harness):
    bad = _FakeProviderError("Incorrect API key provided", status_code=401, body_text="invalid api key")
    c1 = harness.make_client(KEY1, [bad])
    c2 = harness.make_client(KEY2, [("on the second key", "stop", 10)])

    assert _run([_step()]) == "on the second key"

    assert c1.call_count == 1 and c2.call_count == 1
    assert _key(harness, KEY1)["unhealthy"] is True
    assert _key(harness, KEY2)["unhealthy"] is False
    assert not harness.clock.waits and not harness.sleeps


def test_a_401_on_the_only_key_moves_to_the_next_step(harness):
    bad = _FakeProviderError("Forbidden", status_code=403, body_text="project suspended")
    c1 = harness.make_client(KEY1, [bad])
    harness.make_client(KEY20, [("fallback", "stop", 5)])

    assert _run([_step(), _step(KEY20, MODEL_20)]) == "fallback"

    assert c1.call_count == 1
    assert _key(harness, KEY1)["unhealthy"] is True


@pytest.mark.parametrize("status,body", [
    (402, "payment required"),
    (400, "Your credit balance is too low to access the API. Please go to Plans & Billing to purchase credits."),
])
def test_a_billing_error_is_treated_like_an_auth_error_not_as_a_malformed_request(harness, status, body):
    exc = _FakeProviderError("billing", status_code=status, body_text=body)
    c1 = harness.make_client(KEY1, [exc])
    harness.make_client(KEY20, [("fallback", "stop", 5)])

    assert _run([_step(), _step(KEY20, MODEL_20)]) == "fallback"     # a 400 would have raised

    assert c1.call_count == 1
    assert _key(harness, KEY1)["unhealthy"] is True


# ---------------------------------------------------------------------------
# 3. Rate limits
# ---------------------------------------------------------------------------

def test_a_429_with_another_free_key_retries_on_it_at_once(harness):
    limited = _FakeProviderError("Too Many Requests", status_code=429, body_text="requests per minute")
    c1 = harness.make_client(KEY1, [limited])
    c2 = harness.make_client(KEY2, [("served by key 2", "stop", 10)])

    assert _run([_step()]) == "served by key 2"

    assert c1.call_count == 1 and c2.call_count == 1
    assert not harness.clock.waits and not harness.sleeps          # no waiting at all
    assert _key(harness, KEY1)["blocked"] is True                   # the balancer holds it out
    assert _key(harness, KEY1)["unhealthy"] is False                # a 429 says nothing about the key


def test_a_short_retry_after_is_waited_out_by_the_balancer_then_the_same_key_is_used_again(harness):
    limited = _FakeProviderError("Too Many Requests", status_code=429, body_text="rate limit",
                                 headers={"retry-after": "2"})
    c1 = harness.make_client(KEY1, [limited, ("after the wait", "stop", 10)])

    assert _run([_step()]) == "after the wait"

    assert c1.call_count == 2
    assert 2.0 <= sum(harness.clock.waits) < 4.0                    # the Retry-After, within the acquire wait
    assert not harness.sleeps                                       # the wait was the balancer's, not a sleep


def test_a_long_retry_after_moves_to_the_next_step_without_waiting(harness):
    limited = _FakeProviderError("Too Many Requests", status_code=429, body_text="rate limit",
                                 headers={"retry-after": "30"})
    c1 = harness.make_client(KEY1, [limited])
    harness.make_client(KEY20, [("next step", "stop", 5)])

    assert _run([_step(), _step(KEY20, MODEL_20)]) == "next step"

    assert c1.call_count == 1
    assert not harness.clock.waits and not harness.sleeps


def test_a_zero_quota_429_moves_on_even_though_another_key_is_free(harness):
    zero = _FakeProviderError('quota exceeded: "quota_limit_value": "0"', status_code=429,
                              body_text='"quota_limit_value": "0"')
    harness.make_client(KEY1, [zero])
    c2 = harness.make_client(KEY2, [("must not be used", "stop", 1)])
    harness.make_client(KEY20, [("next step", "stop", 5)])

    assert _run([_step(), _step(KEY20, MODEL_20)]) == "next step"

    assert c2.call_count == 0


# ---------------------------------------------------------------------------
# 4. Server errors and connection failures
# ---------------------------------------------------------------------------

def test_a_5xx_is_retried_after_1s_then_2s(harness):
    err = _FakeProviderError("Service temporarily unavailable", status_code=503, body_text="upstream error")
    c1 = harness.make_client(KEY1, [err, err, ("third time lucky", "stop", 7)])

    assert _run([_step()]) == "third time lucky"

    assert c1.call_count == 3
    assert harness.sleeps == [1.0, 2.0]


def test_three_failed_attempts_move_to_the_next_step(harness):
    err = _FakeProviderError("Bad gateway", status_code=502, body_text="upstream error")
    c1 = harness.make_client(KEY1, [err, err, err])
    harness.make_client(KEY20, [("next step", "stop", 5)])

    assert _run([_step(), _step(KEY20, MODEL_20)]) == "next step"

    assert c1.call_count == 3
    assert harness.sleeps == [1.0, 2.0]
    assert _key(harness, KEY1)["unhealthy"] is False                # a blip is no verdict on the key


def test_a_connection_error_is_retried_like_a_5xx(harness):
    conn = llm_client.GroqAPIConnectionError(request=httpx.Request("POST", "https://example.invalid/v1"))
    c1 = harness.make_client(KEY1, [conn, ("recovered", "stop", 7)])

    assert _run([_step()]) == "recovered"

    assert c1.call_count == 2
    assert harness.sleeps == [1.0]


def test_the_lease_is_released_before_the_backoff_sleep(harness):
    err = _FakeProviderError("Service temporarily unavailable", status_code=503, body_text="upstream error")
    harness.make_client(KEY1, [err, ("ok", "stop", 7)])

    _run([_step()])

    assert harness.in_flight_at_sleep == [0]                        # nobody sleeps holding a key


# ---------------------------------------------------------------------------
# 5. Never retried, and shrunk
# ---------------------------------------------------------------------------

def test_a_malformed_request_raises_and_is_not_passed_to_the_next_step(harness):
    bad = _FakeProviderError("Invalid request body", status_code=400, body_text="unrecognized field 'foo'")
    c1 = harness.make_client(KEY1, [bad])
    c20 = harness.make_client(KEY20, [("must not be used", "stop", 1)])

    with pytest.raises(OpenAIAPIStatusError):
        _run([_step(), _step(KEY20, MODEL_20)])

    assert c1.call_count == 1 and c20.call_count == 0
    assert _key(harness, KEY1)["unhealthy"] is False and _key(harness, KEY1)["in_flight"] == 0


def test_context_length_shrinks_the_prompt_and_retries_the_same_step(harness):
    exc = _FakeProviderError("Bad request", status_code=400,
                             body_text="this model's maximum context length is 4096 tokens")
    c1 = harness.make_client(KEY1, [exc, ("after shrinking", "stop", 9)])
    long_content = "relevant context. " * 500

    assert _run([_step()], long_content) == "after shrinking"

    assert c1.call_count == 2
    assert len(c1.prompts[1]) < len(c1.prompts[0])
    assert _key(harness, KEY1)["unhealthy"] is False and _key(harness, KEY1)["blocked"] is False


def test_an_oversize_413_is_shrunk_not_waited_for(harness):
    exc = _FakeProviderError(
        "Rate limit reached on tokens per minute (TPM): Limit 8000, Requested 10331, please reduce your rate.",
        status_code=413, body_text="Limit 8000, Requested 10331")
    c1 = harness.make_client(KEY1, [exc, ("after shrinking", "stop", 9)])

    assert _run([_step()], "relevant context. " * 500) == "after shrinking"

    assert c1.call_count == 2
    assert not harness.clock.waits and not harness.sleeps
    assert _key(harness, KEY1)["blocked"] is False                  # the key was fine; the request was too big


# ---------------------------------------------------------------------------
# 6. Skipped steps, exhaustion, shutdown
# ---------------------------------------------------------------------------

def test_a_step_whose_pool_has_no_key_is_skipped(harness):
    c20 = harness.make_client(KEY20, [("only the second step has a key", "stop", 5)])

    assert _run([_step(), _step(KEY20, MODEL_20)]) == "only the second step has a key"

    assert c20.call_count == 1


def test_every_step_failing_raises_chain_exhausted(harness):
    err = _FakeProviderError("Bad gateway", status_code=502, body_text="upstream error")
    harness.make_client(KEY1, [err, err, err])

    with pytest.raises(ChainExhaustedError):
        _run([_step()])


def test_a_shutdown_during_the_backoff_surfaces_as_itself_and_frees_the_key(harness, monkeypatch):
    err = _FakeProviderError("Service temporarily unavailable", status_code=503, body_text="upstream error")
    harness.make_client(KEY1, [err])

    def stop(seconds, session_id=None):
        raise llm_client.ShutdownRequested("shutdown requested during rate-limit wait")

    monkeypatch.setattr(llm_client, "_interruptible_sleep", stop)

    with pytest.raises(llm_client.ShutdownRequested):               # not wrapped into ChainExhaustedError
        _run([_step()])

    assert _key(harness, KEY1)["in_flight"] == 0
