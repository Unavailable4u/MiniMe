"""
tests/manual/test_perplexity.py -- PV-05 (provider_consolidation_guide.md).

Hits the REAL Perplexity Search API with PERPLEXITY_API_KEY (the variable name
in eo/model_catalog.py). Skipped when that variable is unset. Not run in CI
(see tests/manual/conftest.py, which also keeps utils.web_search.search() real
here instead of the mock every other test gets).

What it proves that the unit tests cannot: that api.perplexity.ai accepts the
request body utils/web_search.py builds (query, max_results,
search_domain_filter), that the reply has the fields the
mapping reads, that the domain filter really restricts the results, and that a
bad key comes back as an empty list and not an exception.

Each test is one billed Search request, so a whole run is 6 requests.

Run from backend/, with your venv active:

    PERPLEXITY_API_KEY=... python -m pytest tests/manual/test_perplexity.py -v -s

(or put the key in .env; this file calls load_dotenv()). Never paste a key into
a test file, a log or a chat.
"""
import os
from urllib.parse import urlparse

import pytest
from dotenv import load_dotenv

load_dotenv()

pytestmark = [
    pytest.mark.manual,
    pytest.mark.skipif(not os.getenv("PERPLEXITY_API_KEY"),
                       reason="PERPLEXITY_API_KEY not set"),
]

from utils import web_search  # noqa: E402


@pytest.fixture(autouse=True)
def _perplexity_backend(monkeypatch):
    monkeypatch.setenv("SEARCH_BACKEND", "perplexity")
    monkeypatch.setattr(web_search, "_warned_once", set())


def _host(url):
    return (urlparse(url).hostname or "").lower()


def test_a_plain_search_returns_results_in_the_documented_shape():
    results = web_search.search("python requests library documentation", max_results=5,
                                agent_name="pv05_manual")
    print([(r["title"], r["url"]) for r in results])
    assert 1 <= len(results) <= 5
    for r in results:
        assert set(r) == {"url", "snippet", "title"}
        assert r["url"].startswith("http")
        assert isinstance(r["snippet"], str) and isinstance(r["title"], str)
    assert any(r["snippet"] for r in results)


def test_max_results_is_honoured():
    results = web_search.search("wikipedia lithium iron phosphate battery", max_results=2,
                                agent_name="pv05_manual")
    assert 1 <= len(results) <= 2


def test_a_domain_filter_restricts_the_results():
    results = web_search.search("python packaging user guide", domains=["python.org"],
                                max_results=5, agent_name="pv05_manual")
    print([r["url"] for r in results])
    assert results, "no results for a query that python.org certainly answers"
    assert all(_host(r["url"]).endswith("python.org") for r in results)


def test_several_domains_in_one_call():
    domains = ["reddit.com", "news.ycombinator.com"]
    results = web_search.search("rust vs go for backend services", domains=domains,
                                max_results=5, agent_name="pv05_manual")
    print([r["url"] for r in results])
    assert all(any(_host(r["url"]).endswith(d) for d in domains) for r in results)


def test_the_unicode_query_is_accepted():
    results = web_search.search("Übergangswiderstand Steckverbinder Messung", max_results=3,
                                agent_name="pv05_manual")
    assert isinstance(results, list)


def test_a_bad_key_is_an_empty_list_not_an_exception(monkeypatch, capsys):
    bad = "dummy-search-key-" + "a" * 20   # low entropy on purpose (gitleaks)
    monkeypatch.setenv("PERPLEXITY_API_KEY", bad)
    assert web_search.search("anything", agent_name="pv05_manual") == []
    out = capsys.readouterr().out
    assert "401" in out
    assert bad not in out
