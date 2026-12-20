"""PV-17: agents/generic_worker.py no longer keeps its own PROVIDER_DEFAULT_MODEL table.

The table (groq, cerebras, openrouter, mistral, gemini, huggingface and cloudflare models) had one reader,
eo/quota_sentinel.py's _model_for(), deleted in PV-15. The default model of each chat provider is now read from the
catalog by eo/dynamic_chain.PROVIDER_DEFAULT_MODEL (tests/unit/test_dynamic_chain_catalog.py pins that one).
"""
import eo.registry  # noqa: F401 -- the one safe import order (conftest.py): the registry first, then generic_worker
from agents import generic_worker
from eo import dynamic_chain


def test_generic_worker_has_no_provider_default_model_table():
    assert not hasattr(generic_worker, "PROVIDER_DEFAULT_MODEL")


def test_the_catalog_backed_table_is_still_there():
    assert set(dynamic_chain.PROVIDER_DEFAULT_MODEL) == {"groq", "gemini", "anthropic"}
