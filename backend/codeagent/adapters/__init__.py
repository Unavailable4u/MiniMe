"""
codeagent/adapters/ -- model adapters for the M2C server (patch S05).

One module per provider family, all speaking the provider-neutral interface
defined in codeagent/model_adapter.py:

    openai_compat.py   OpenAI-compatible chat completions with native tool use
                       (Groq, Mistral, Gemini's OpenAI layer, the Hugging Face
                       router, OpenRouter, or any other base URL). First adapter,
                       build plan decision D3. A Gemini-native adapter is planned
                       third; it is a separate patch.
    anthropic_native.py  Native Anthropic Messages API with tool use (PV-03):
                       the Anthropic adapter planned second. Registered below;
                       nothing selects it until codeagent/wiring.py changes
                       (PV-13).
    toolcalls.py       Tolerant tool-call parsing, ported from MiniLocker
                       (decision D12). Pure functions, no network.

Nothing is imported here on purpose. `import codeagent.adapters.toolcalls`
must stay cheap and must not drag in the OpenAI SDK, `utils.llm_client` (and
through it Redis, the database layer and every provider SDK) or any other
heavy module; import the module you need explicitly.

NAMESPACE NOTE. This patch deliberately does not create backend/codeagent/
__init__.py: patch S04 creates it in parallel. Until both are applied
`codeagent` is a plain namespace package, which is enough for
`from codeagent.adapters import toolcalls` and for the tests under
backend/tests/unit/test_codeagent_*.py to import it. Once S04's file exists
it becomes a regular package and nothing here changes.
"""

# Registry (PV-03): adapter name -> (module, class), resolved lazily so importing this package stays free.
ADAPTERS = {
    "openai_compat": ("codeagent.adapters.openai_compat", "OpenAICompatAdapter"),
    "anthropic_native": ("codeagent.adapters.anthropic_native", "AnthropicNativeAdapter"),
}


def adapter_class(name: str):
    """The adapter class registered under `name`; imports its module on first use."""
    import importlib

    module, cls = ADAPTERS[name]
    return getattr(importlib.import_module(module), cls)


__all__: list = ["ADAPTERS", "adapter_class"]
