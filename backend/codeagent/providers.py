"""
codeagent/providers.py -- the code agent's provider chain, adapter kind and effort options (patch PV-13).

WHAT THIS IS. Until PV-13 the code agent named its own providers (codeagent/hello.py kept a private tuple of
three free-tier providers and used the first one with a key). From PV-13 the chain comes from the model catalog
(eo/model_catalog.py), the one place that knows which models exist, which key pool serves each and how effort
maps to each provider's parameter:

    slot_chain("code")  ->  haiku-5-5 (Anthropic), gpt-oss-120b (Groq), gemini-3-1-flash-lite (Gemini), then the tail

A step is kept only when its pool has a configured key (`pool_keys`). With MINIME_USE_DEV_KEYS=1 a pool's only
key is its DEV_* key, so the agent starts with just DEV_ANTHROPIC_API_KEY set, or just DEV_GROQ_API_KEY.

THE STEP. {"provider", "model", "pool", "key_env"}. `key_env` is the NAME of the pool's first configured key and
is only a HINT: when a step is leased (adapters/openai_compat.py, `lease_for`), the balancer picks the key that
is free and `key_env` is its `preferred` argument. Names only, never a key value, in this module or in a log.

M2C_HELLO_MODEL. It used to name the one model of the one provider. It now replaces the model of the FIRST step
only, so a developer can still point the agent at a different model; the later steps keep the catalog's models.

EFFORT. `effort_options(provider, model, session_id)` is the `provider_options` a call to that model carries:
`{"effort": v}` for Anthropic (the native adapter turns it into output_config), `{"reasoning_effort": v}` for
Gemini and for Groq's gpt-oss, `{}` for any other model (qwen on Groq takes no low/medium/high, and a model the
catalog does not know is left alone). The value is effort_value(effort_level(mode_for(session_id), "heavy"),
model_key): the code slot is class `heavy`. mode_for(run) is the RUN mode (fast .. beast), "auto" when nothing
binds one. Nothing in codeagent/ binds a run id to a run mode today, so a code run gets the `auto` row of the
effort table until it does; that default is deliberate, not a guess.

NO IMPORT OF wiring, loop OR hello: hello and loop import this module.
"""
from __future__ import annotations

import logging
import os
from typing import AsyncIterator, Mapping, Sequence

from codeagent.model_adapter import ModelAdapter, ModelAdapterError, ModelEvent, ModelRequest
from eo import model_catalog as catalog
from utils.llm_errors import ErrorBucket

log = logging.getLogger("codeagent.adapter")

CODE_SLOT = "code"
MODEL_OVERRIDE_ENV = "M2C_HELLO_MODEL"
EFFORT_CLASS = "heavy"                       # SLOT_EFFORT_CLASS["code"]

# provider kind (PROVIDERS[...]["kind"]) -> name in codeagent.adapters.ADAPTERS
_ADAPTER_BY_KIND = {
    "openai_compat": "openai_compat",
    "anthropic": "anthropic_native",
}


def code_chain(environ=None) -> list:
    """The code slot's chain as steps {"provider", "model", "pool", "key_env"}, in the catalog's order, keeping
    only the steps whose pool has a configured key. Empty when no pool has one. Names only, never a value.
    `environ` is a mapping to read instead of os.environ (the wiring passes the one it was given)."""
    env = os.environ if environ is None else environ
    steps = []
    for step in catalog.slot_chain(CODE_SLOT):
        names = catalog.pool_keys(step["pool"], env)
        if not names:
            continue
        steps.append({"provider": step["provider"], "model": step["model"], "pool": step["pool"],
                      "key_env": names[0]})
    override = env.get(MODEL_OVERRIDE_ENV)
    if steps and isinstance(override, str) and override.strip():
        steps[0]["model"] = override.strip()
    return steps


def adapter_kind(provider) -> str:
    """The adapters.ADAPTERS name that speaks to `provider`: "anthropic_native" for Anthropic, "openai_compat"
    for the OpenAI-compatible providers (Groq, Gemini). ValueError for a provider the catalog does not
    know or one that is not a chat provider (the search provider)."""
    spec = catalog.PROVIDERS.get(provider) if isinstance(provider, str) else None
    name = _ADAPTER_BY_KIND.get(spec.get("kind")) if spec else None
    if name is None:
        raise ValueError(f"no adapter for provider {provider!r}")
    return name


def pool_for(provider, model):
    """The catalog pool that serves a (provider, model id) pair, or None for a model the catalog does not know."""
    key = catalog.model_key_for(provider, model)
    return catalog.MODELS[key]["pool"] if key else None


def missing_keys_message() -> str:
    """The setting names to show when no provider key is set: one name per key family, names only."""
    names = [catalog.POOLS[pool]["key_prefix"] + "1" for pool in ("anthropic", "groq-120b", "gemini")]
    return " / ".join(names)


def effort_options(provider, model, session_id=None) -> dict:
    """The provider_options that carry the code slot's effort to `provider`/`model`; {} when the model takes
    none (see the module docstring). Never raises."""
    try:
        key = catalog.model_key_for(provider, model)
        if key is None:
            return {}
        if provider == "groq" and "gpt-oss" not in key:
            return {}
        from eo import run_settings
        level = catalog.effort_level(run_settings.mode_for(session_id), EFFORT_CLASS)
        value = catalog.effort_value(level, key)
    except Exception:                                    # noqa: BLE001 -- effort is an optimisation, never a failure
        return {}
    if provider == "anthropic":
        return {"effort": value}
    if provider in ("groq", "gemini"):
        return {"reasoning_effort": value}
    return {}


class ChainAdapter(ModelAdapter):
    """Several adapters behind one: the request goes to the first, and to the next only when the first failed BEFORE
    any output and the failure is one another provider could cure (the rule of the single-family adapters). Used
    where one adapter object has to serve a mixed chain (hello.get_adapter); the agent loop does not need it, it
    walks its own chain and builds one adapter per step."""

    def __init__(self, adapters: Sequence[ModelAdapter]):
        if not adapters:
            raise ValueError("a chain adapter needs at least one adapter")
        self.adapters = tuple(adapters)

    async def stream(self, request: ModelRequest) -> AsyncIterator[ModelEvent]:
        last = None
        for adapter in self.adapters:
            try:
                async for ev in adapter.stream(request):
                    yield ev
                return
            except ModelAdapterError as err:
                last = err
                if err.emitted_output or err.code == "tool_use_failed" or err.bucket in (
                        ErrorBucket.MALFORMED_REQUEST, ErrorBucket.CONTEXT_LENGTH_EXCEEDED):
                    raise
        if last is not None:
            raise last
        raise ModelAdapterError(ErrorBucket.TRANSIENT_NETWORK, code="provider_unavailable",
                                message="No model is available right now. Please try again in a moment.")


def build_adapter(chain: Sequence[Mapping]) -> "ModelAdapter | None":
    """One adapter for a code chain: consecutive steps of the same adapter kind share an adapter, and a chain that
    mixes kinds becomes a ChainAdapter over them, in order. None for an empty chain."""
    from codeagent.adapters import adapter_class
    groups: list = []                      # [(adapter name, [steps])]
    for step in chain:
        name = adapter_kind(step["provider"])
        if groups and groups[-1][0] == name:
            groups[-1][1].append(step)
        else:
            groups.append((name, [step]))
    adapters = [adapter_class(name).from_chain(steps) for name, steps in groups]
    if not adapters:
        return None
    return adapters[0] if len(adapters) == 1 else ChainAdapter(adapters)
