"""
tests/unit/test_pv09_private_worker_selectors.py -- PV-09 of the provider consolidation.

Four agents keep their own private `_select_workers` (reviewer,
extraction_table_builder, note_table_builder, security_scanner). They ranked the
accounts by today's usage and took `ranked[:worker_count]`, which was fine with
dozens of accounts and silently cut a five-worker pool to four once the registry
became a view of the catalog (one entry per configured key). PV-09's rule is that
no mode loses parallel workers, so each now returns EXACTLY `worker_count`
entries, cycling the ranked accounts. The keys are hints (PD-11).

Also pins the one transitional change in security_scanner: a catalog key name has
no Cloudflare token pair, so `_token_env_for` hands it back unchanged instead of
raising, and the scanner's existing fallback to the raw tool findings applies
until PV-11c moves it onto slot_chain("code").
"""
import pytest

from agents import extraction_table_builder, note_table_builder, reviewer, security_scanner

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
    monkeypatch.setattr(mod, "AGENT_CAPABILITIES", caps)
    monkeypatch.setattr(mod, "get_quota_snapshot", lambda: {})
    return mod


def _names(module, result):
    return [r["account_id_env"] for r in result] if module is security_scanner else list(result)


@pytest.mark.parametrize("count", [1, 2, 3, 4, 5, 8])
def test_exactly_worker_count_entries(module, count):
    assert len(module._select_workers(count)) == count


def test_more_workers_than_accounts_cycles_the_ranked_accounts(module):
    names = _names(module, module._select_workers(5))
    assert names[:3] == list(THREE)
    assert names[3:] == list(THREE)[:2]


def test_every_entry_is_a_configured_account(module):
    assert set(_names(module, module._select_workers(11))) <= set(THREE)


def test_zero_workers_returns_nothing(module):
    assert module._select_workers(0) == []


def test_an_empty_pool_still_raises(module, monkeypatch):
    monkeypatch.setattr(module, "AGENT_CAPABILITIES", {})
    with pytest.raises(RuntimeError):
        module._select_workers(2)


def test_the_least_used_account_still_comes_first(module, monkeypatch):
    monkeypatch.setattr(module, "get_quota_snapshot", lambda: {
        "PROD_GROQ_120B_KEY_1": {"pct": 0.9}, "PROD_GEMINI_KEY_1": {"pct": 0.1}, "PROD_ANTHROPIC_KEY_1": {"pct": 0.5},
    })
    assert _names(module, module._select_workers(4)) == [
        "PROD_GEMINI_KEY_1", "PROD_ANTHROPIC_KEY_1", "PROD_GROQ_120B_KEY_1", "PROD_GEMINI_KEY_1",
    ]


def test_scanner_slot_for_a_catalog_key_is_not_an_error():
    slot = security_scanner._slot_for("PROD_GEMINI_KEY_1")
    assert slot == {"label": "PROD_GEMINI_KEY_1", "account_id_env": "PROD_GEMINI_KEY_1",
                    "token_env": "PROD_GEMINI_KEY_1"}


def test_scanner_still_derives_the_cloudflare_pairs_and_still_rejects_other_names():
    assert security_scanner._token_env_for("CLOUDFLARE_ACCOUNT_ID_4") == "CLOUDFLARE_API_KEY_4"
    assert security_scanner._token_env_for("CF_SCANNER_RESERVE_2_ACCOUNT_ID") == "CF_SCANNER_RESERVE_2_API_TOKEN"
    with pytest.raises(ValueError):
        security_scanner._token_env_for("SOMETHING_ELSE")
