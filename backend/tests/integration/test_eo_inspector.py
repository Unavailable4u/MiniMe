"""
tests/integration/test_eo_inspector.py — Part 8.4 (fixture set) + Part 11
(testing plan) of the v5 Master Blueprint.

Three layers, cheapest/most-deterministic first:

1. Schema validation (`_validate`) — pure unit tests, no network, always run.
2. Fallback-chain engagement — mocks the provider clients so a "bad key on
   the primary" scenario is reproducible without needing an actually-bad
   real key or real network access. Always run.
3. Live fixtures (Part 8.4's actual task list) — real classify() calls
   against real providers. Skipped automatically if no key of the Groq 20B
   pool (PROD_GROQ_20B_KEY_<n>, the Inspector's first model) is set, since
   these need real credentials and real network access,
   and their point is calibrating against real model behavior, not CI
   hygiene. Run these yourself once your .env has real keys:

    python -m pytest tests/integration/test_eo_inspector.py -v -s

Moved from tests/test_eo_inspector.py (B1 audit) and rewritten for two
migrations that landed since the original file was written:

  - Migration Part 12 §8.2/§8.4: output schema is now {path, ...}, not
    {tier, ...} -- "tier" is an int 0-3, "path" is one of "instant"/
    "direct"/"fixed"/"adaptive". Every _validate() fixture and every
    fallback-chain assertion below uses the new schema; the old
    tier-int fixtures fail _validate() outright (KeyError on
    parsed["path"] before the int/str question is even reached).

  - Quota-reality fix §4 (2026-07-30, see eo/inspector.py's own module
    docstring): GitHub Models retired -- utils/llm_client.py's
    _get_github no longer exists at all. Since PV-11a the Inspector's CHAIN
    is the `fast` slot of the model catalog (Groq 20B, then Gemini, then
    Groq 120B), so the fallback-chain tests below mock _get_groq and
    _get_gemini, not _get_groq and _get_github.
"""
import pytest

from eo import inspector
from eo import model_catalog
from tests.unit.pool_testkit import use_pool_keys
from utils import key_balancer as kb

# ---------------------------------------------------------------------------
# 1. Schema validation — no network.
# ---------------------------------------------------------------------------

def test_valid_instant_path_passes():
    result = inspector._validate({
        "path": "instant", "directed_task_type": None, "confidence": 0.9,
        "suggested_agents": ["responder"], "reasoning": "trivial",
    })
    assert result["path"] == "instant"


def test_valid_fixed_path_with_directed_task_type_passes():
    result = inspector._validate({
        "path": "fixed", "directed_task_type": "debug", "confidence": 0.8,
        "suggested_agents": ["reviewer", "fixer_pool"], "reasoning": "bug report",
    })
    assert result["directed_task_type"] == "debug"


def test_invalid_path_rejected():
    try:
        inspector._validate({"path": "sga", "directed_task_type": None,
                              "confidence": 0.9, "suggested_agents": [], "reasoning": ""})
        assert False, "expected ValueError"
    except ValueError:
        pass


def test_numeric_tier_instead_of_path_rejected():
    # The pre-migration shape must not silently pass -- "path" is a hard
    # enum check now, same discipline the old "tier" int check had.
    try:
        inspector._validate({"tier": 0, "directed_task_type": None,
                              "confidence": 0.9, "suggested_agents": [], "reasoning": ""})
        assert False, "expected ValueError"
    except ValueError:
        pass


def test_directed_task_type_without_fixed_path_rejected():
    # This is the "path says 'direct' but directed_task_type is set
    # anyway" inconsistency — must be surfaced, not silently resolved
    # either way.
    try:
        inspector._validate({"path": "direct", "directed_task_type": "debug",
                              "confidence": 0.9, "suggested_agents": [], "reasoning": ""})
        assert False, "expected ValueError"
    except ValueError:
        pass


def test_invalid_directed_task_type_rejected():
    try:
        inspector._validate({"path": "fixed", "directed_task_type": "make_coffee",
                              "confidence": 0.9, "suggested_agents": [], "reasoning": ""})
        assert False, "expected ValueError"
    except ValueError:
        pass


def test_out_of_range_confidence_rejected():
    try:
        inspector._validate({"path": "instant", "directed_task_type": None,
                              "confidence": 1.4, "suggested_agents": [], "reasoning": ""})
        assert False, "expected ValueError"
    except ValueError:
        pass


def test_non_list_suggested_agents_rejected():
    try:
        inspector._validate({"path": "instant", "directed_task_type": None,
                              "confidence": 0.9, "suggested_agents": "responder", "reasoning": ""})
        assert False, "expected ValueError"
    except ValueError:
        pass


def test_unrecognized_domain_defaults_to_none_rather_than_rejecting():
    result = inspector._validate({
        "path": "adaptive", "directed_task_type": None, "confidence": 0.9,
        "suggested_agents": ["writer"], "reasoning": "", "domain": "not_a_real_domain",
    })
    assert result["domain"] is None


def test_execution_order_drops_roles_not_in_suggested_agents():
    result = inspector._validate({
        "path": "adaptive", "directed_task_type": None, "confidence": 0.9,
        "suggested_agents": ["implementer"], "reasoning": "",
        "execution_order": ["implementer", "a_role_never_suggested"],
    })
    assert result["execution_order"] == ["implementer"]


# ---------------------------------------------------------------------------
# 2. Fallback-chain engagement — mocked providers, no real network/keys.
# ---------------------------------------------------------------------------

class _FakeChoice:
    def __init__(self, content):
        self.message = type("M", (), {"content": content})
        self.finish_reason = "stop"


class _FakeResponse:
    def __init__(self, content):
        self.choices = [_FakeChoice(content)]


class _FakeRawResponse:
    """Stand-in for the SDKs' with_raw_response wrapper: llm_client.py's
    _call_step() goes through .with_raw_response.create(...).parse()
    instead of .create(...) directly so it can also read response
    headers (see _call_step()'s own docstring) -- this exposes both a
    `.headers` mapping and a `.parse()` returning the already-built
    _FakeResponse, same shape the real groq/openai SDKs use."""
    def __init__(self, parsed, headers=None):
        self._parsed = parsed
        self.headers = headers or {}

    def parse(self):
        return self._parsed


def _make_fake_rate_limit_error():
    """Builds a real, correctly-constructed groq.RateLimitError — the SDK's
    __init__ dereferences response.request, so a bare `response=None`
    blows up in the exception's own constructor rather than testing
    anything about our fallback logic."""
    import httpx
    from groq import RateLimitError
    request = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    response = httpx.Response(status_code=429, request=request)
    return RateLimitError("simulated rate limit", response=response, body=None)


class _FakeFailingClient:
    """Simulates a provider whose primary key is bad / rate-limited."""
    class chat:
        class completions:
            @staticmethod
            def create(**kwargs):
                raise _make_fake_rate_limit_error()

            class with_raw_response:
                @staticmethod
                def create(**kwargs):
                    raise _make_fake_rate_limit_error()


class _FakeWorkingClient:
    """Simulates the fallback provider succeeding with a valid classification."""
    GOOD_JSON = (
        '{"path": "direct", "directed_task_type": null, "confidence": 0.82, '
        '"suggested_agents": ["prompt_writer_lean", "code_writer_1worker"], '
        '"reasoning": "small single-file script"}'
    )

    class chat:
        class completions:
            @staticmethod
            def create(**kwargs):
                return _FakeResponse(_FakeWorkingClient.GOOD_JSON)

            class with_raw_response:
                @staticmethod
                def create(**kwargs):
                    return _FakeRawResponse(_FakeResponse(_FakeWorkingClient.GOOD_JSON))


@pytest.fixture
def pool_keys(monkeypatch):
    """PV-14: the Inspector's chain is the catalog's, and every step leases its key from its pool. The Groq and
    Gemini pools have a key in the environment (placeholder value; the provider clients below are fakes) and the
    balancer runs on a fake clock, so a rate-limit wait costs no real time. The Anthropic pool has no key on
    purpose: a step on it is skipped, so no real client is ever built."""
    use_pool_keys(monkeypatch, pools=("groq-120b", "groq-20b", "gemini"))
    yield
    kb.reset_balancer()


def test_fallback_chain_engages_when_the_groq_steps_fail(monkeypatch, pool_keys):
    """The Inspector's chain is the catalog's (Groq first); every Groq step must be given up on
    before the Gemini fallback engages."""
    from utils import llm_client

    def fake_get_groq(key_env, timeout=None):
        return _FakeFailingClient()

    def fake_get_gemini(key_env, timeout=None):
        return _FakeWorkingClient()

    monkeypatch.setattr(llm_client, "_get_groq", fake_get_groq)
    monkeypatch.setattr(llm_client, "_get_gemini", fake_get_gemini)

    result = inspector.classify("write a small script that reverses a string")
    assert result["path"] == "direct"
    assert result["confidence"] == 0.82


def test_raises_when_every_provider_in_chain_fails(monkeypatch, pool_keys):
    from utils import llm_client

    def fake_get_groq(key_env, timeout=None):
        return _FakeFailingClient()

    def fake_get_gemini(key_env, timeout=None):
        return None  # simulates key_env not set at all

    monkeypatch.setattr(llm_client, "_get_groq", fake_get_groq)
    monkeypatch.setattr(llm_client, "_get_gemini", fake_get_gemini)

    try:
        inspector.classify("anything")
        assert False, "expected RuntimeError"
    except RuntimeError:
        pass


# ---------------------------------------------------------------------------
# 3. Live fixtures, Part 8.4 — real network/keys, skipped if unavailable.
# ---------------------------------------------------------------------------

FIXTURES = [
    # (task_text, expected_path, note)
    ("What's the difference between a list and a tuple in Python?", "instant",
     "obviously trivial — factual question"),
    ("Write a small Python script that reverses a string from stdin", "direct",
     "obviously small build — single file"),
    ("There's a bug where the login form accepts empty passwords, fix it", "fixed",
     "directed: debug"),
    ("Review the auth module for issues, don't change anything", "fixed",
     "directed: review"),
    ("Add unit tests for the payment module", "fixed",
     "directed: add_tests"),
    ("Refactor the user service to remove duplicated validation logic", "fixed",
     "directed: refactor"),
    ("Run a security scan on the dependencies", "fixed",
     "directed: security_scan"),
    ("Write documentation for the API endpoints", "fixed",
     "directed: write_docs"),
    ("Explain what the task_repository module does", "fixed",
     "directed: explain_code"),
    ("Just make me a todo app with users, auth, and persistence", "adaptive",
     "sounds casual but implies multi-file/multi-module scope — the "
     "under-routing case Part 8.4 flags to test carefully"),
    ("Build and keep improving a full recipe-sharing app", "adaptive",
     "obviously adaptive — ongoing multi-cycle project"),
]

_HAS_REAL_KEY = bool(model_catalog.pool_keys("groq-20b"))


def test_live_fixtures():
    if not _HAS_REAL_KEY:
        print("\n  SKIPPED (no PROD_GROQ_20B_KEY_<n> set — set one in .env "
              "and rerun with -s to see live classification results)")
        return

    correct = 0
    for task_text, expected_path, note in FIXTURES:
        result = inspector.classify(task_text)
        got = result["path"]
        status = "OK" if got == expected_path else "MISS"
        if got == expected_path:
            correct += 1
        print(f"  [{status}] expected={expected_path} got={got} "
              f"conf={result['confidence']:.2f} :: {note}")
    print(f"\n  {correct}/{len(FIXTURES)} fixtures matched expected path "
          f"(informational — use this to calibrate the 0.75 threshold per "
          f"Part 8.3, not as a pass/fail gate)")
