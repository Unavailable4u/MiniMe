"""
tests/manual/test_reasoning_effort.py -- PV-08 (provider_consolidation_guide.md, 4.5).

Hits the REAL providers with the free/dev keys (DEV_GROQ_API_KEY,
DEV_GEMINI_API_KEY, DEV_ANTHROPIC_API_KEY, the names in eo/model_catalog.py's
pools). Each test is skipped when its own key is unset. Not run in CI.

What it proves that the unit tests cannot: that every effort VALUE the catalog
can produce (EFFORT_PARAM) is accepted by the provider it is sent to, through
the same request shape utils/llm_client.py builds. The one that matters most is
Gemini's lowest level, "minimal", sent as `reasoning_effort` on the
OpenAI-compatible endpoint: Google's page confirms thinking levels for Gemini 3
natively, but this exact combination (compat endpoint + "minimal") was NOT
verifiable when PV-08 was written. If that test fails with a 400, change
EFFORT_PARAM["gemini"]["min"] to "low" in eo/model_catalog.py and the
documented-corner test in tests/unit/test_llm_client_effort.py with it.

Each call asks for a tiny answer; a whole run costs a fraction of a cent.

Run from backend/, with your venv active:

    DEV_GROQ_API_KEY=... DEV_GEMINI_API_KEY=... DEV_ANTHROPIC_API_KEY=... \\
        python -m pytest tests/manual/test_reasoning_effort.py -v -s

(or put the keys in .env; this file calls load_dotenv()). Never paste a key
into a test file, a log or a chat.
"""
import os

import pytest
from dotenv import load_dotenv

load_dotenv()

pytestmark = pytest.mark.manual

from eo import model_catalog  # noqa: E402
from utils import llm_client  # noqa: E402

PROMPT = "Reply with the single word: pong"
SYSTEM = "You are a terse assistant."


def _needs(key_env):
    return pytest.mark.skipif(not os.getenv(key_env), reason=f"{key_env} not set")


@_needs("DEV_GROQ_API_KEY")
@pytest.mark.parametrize("effort", model_catalog.effort_values("groq"))
def test_groq_gpt_oss_accepts_every_effort_value(effort):
    client = llm_client._get_groq("DEV_GROQ_API_KEY")
    model = model_catalog.MODELS["gpt-oss-20b"]["id"]
    budget = llm_client._max_tokens_for("groq", model, {"max_tokens": 200, "effort": effort})
    text, usage, finish, _headers = llm_client._call_step(
        client, model, SYSTEM, PROMPT, max_tokens=budget, provider="groq", reasoning_effort=effort)
    reasoning = getattr(getattr(usage, "completion_tokens_details", None), "reasoning_tokens", None)
    print(f"[groq {effort}] budget={budget} text={text!r} finish={finish} reasoning_tokens={reasoning}")
    assert "pong" in text.lower()


@_needs("DEV_GEMINI_API_KEY")
@pytest.mark.parametrize("effort", model_catalog.effort_values("gemini"))
def test_gemini_accepts_every_effort_value_on_the_openai_compatible_endpoint(effort):
    client = llm_client._get_gemini("DEV_GEMINI_API_KEY")
    model = model_catalog.MODELS["gemini-3-1-flash-lite"]["id"]
    budget = llm_client._max_tokens_for("gemini", model, {"max_tokens": 200, "effort": effort})
    text, usage, finish, _headers = llm_client._call_step(
        client, model, SYSTEM, PROMPT, max_tokens=budget, provider="gemini", reasoning_effort=effort)
    reasoning = getattr(getattr(usage, "completion_tokens_details", None), "reasoning_tokens", None)
    print(f"[gemini {effort}] budget={budget} text={text!r} finish={finish} reasoning_tokens={reasoning}")
    assert "pong" in text.lower()


@_needs("DEV_ANTHROPIC_API_KEY")
@pytest.mark.parametrize("effort", model_catalog.effort_values("anthropic"))
def test_anthropic_accepts_every_effort_value(effort):
    client = llm_client._get_anthropic("DEV_ANTHROPIC_API_KEY")
    model = model_catalog.MODELS["haiku-5-5"]["id"]
    budget = llm_client._max_tokens_for("anthropic", model, {"max_tokens": 200, "effort": effort})
    text, usage, finish, _headers = llm_client._call_anthropic_step(
        client, model, SYSTEM, PROMPT, max_tokens=budget, effort=effort)
    print(f"[anthropic {effort}] budget={budget} text={text!r} finish={finish} usage={usage!r} "
          f"thinking={usage.completion_tokens_details.reasoning_tokens}")
    assert "pong" in text.lower()


@_needs("DEV_GROQ_API_KEY")
@pytest.mark.parametrize("mode", model_catalog.RUN_MODES)
def test_a_catalog_step_resolves_and_runs_in_every_run_mode(mode):
    """slot_chain() step -> run mode -> effort -> a real Groq call. It goes
    through _step_with_effort() and _call_step() directly (not generate_text())
    so that it needs nothing but the key: no Redis, no Postgres."""
    from eo import run_settings

    template = next(s for s in model_catalog.slot_chain("fast") if s["provider"] == "groq")
    step = {**template, "key_env": "DEV_GROQ_API_KEY", "max_tokens": 200}
    with run_settings.scope(None, mode):
        resolved = llm_client._step_with_effort(step, None)
    effort = resolved["effort"]
    client = llm_client._get_groq("DEV_GROQ_API_KEY")
    budget = llm_client._max_tokens_for("groq", resolved["model"], resolved)
    text, _usage, finish, _headers = llm_client._call_step(
        client, resolved["model"], SYSTEM, PROMPT, max_tokens=budget, provider="groq",
        reasoning_effort=llm_client._valid_step_effort(resolved, "groq"))
    print(f"[{mode}] effort={effort} budget={budget} text={text!r} finish={finish}")
    assert "pong" in text.lower()
