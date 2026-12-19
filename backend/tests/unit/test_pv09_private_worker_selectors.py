"""
tests/unit/test_pv09_private_worker_selectors.py -- PV-09 of the provider consolidation,
carried over by PV-12.

Four agents once kept a private `_select_workers` (reviewer,
extraction_table_builder, note_table_builder, security_scanner). They ranked the
accounts by today's usage and took `ranked[:worker_count]`, which was fine with
dozens of accounts and silently cut a five-worker pool to four once the registry
became a view of the catalog (one entry per configured key). PV-09's rule is that
no mode loses parallel workers: a selector returns EXACTLY `worker_count`
entries, cycling the accounts. The keys are hints (PD-11).

PV-12 deleted the four private pickers. Each module's `_select_workers` is now a
thin wrapper over eo/worker_pool.py's shared selection, so the rule is checked
here once more through the four wrappers. The quota ranking is gone for good
(PV-10: nothing is ranked by quota); the order is the preferred pool of the
role's slot first.
"""
import pytest

from agents import extraction_table_builder, note_table_builder, reviewer, security_scanner
from eo import worker_pool

THREE = {
    "PROD_GROQ_120B_KEY_1": {"natural_roles": []},
    "PROD_GEMINI_KEY_1": {"natural_roles": []},
    "PROD_ANTHROPIC_KEY_1": {"natural_roles": []},
}

MODULES = [reviewer, extraction_table_builder, note_table_builder, security_scanner]


@pytest.fixture(params=MODULES, ids=lambda m: m.__name__.split(".")[-1])
def module(request, monkeypatch):
    mod = request.param
    caps = {name: {"natural_roles": [mod.ROLE_TAG]} for name in THREE}
    monkeypatch.setattr(worker_pool, "AGENT_CAPABILITIES", caps)
    return mod


def _ordered(mod):
    """The three accounts in the order the shared selector ranks them."""
    return worker_pool._order_by_preferred_pool(mod.ROLE_TAG, list(THREE))


@pytest.mark.parametrize("count", [1, 2, 3, 4, 5, 8])
def test_exactly_worker_count_entries(module, count):
    assert len(module._select_workers(count)) == count


def test_more_workers_than_accounts_cycles_the_ranked_accounts(module):
    names = module._select_workers(5)
    ordered = _ordered(module)
    assert names[:3] == ordered
    assert names[3:] == ordered[:2]


def test_every_entry_is_a_configured_account(module):
    assert set(module._select_workers(11)) <= set(THREE)


def test_zero_workers_returns_nothing(module):
    assert module._select_workers(0) == []


def test_an_empty_pool_still_raises(module, monkeypatch):
    monkeypatch.setattr(worker_pool, "AGENT_CAPABILITIES", {})
    with pytest.raises(RuntimeError):
        module._select_workers(2)


def test_the_private_pickers_are_gone(module):
    assert not hasattr(module, "_eligible_pool")
    assert not hasattr(module, "get_quota_snapshot")
