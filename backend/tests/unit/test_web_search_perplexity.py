"""
tests/unit/test_web_search_perplexity.py -- PV-05 (provider_consolidation_guide.md,
section PV-05: Perplexity search behind utils/web_search.search()).

What this pins, against the REAL utils/web_search.py code (only the HTTP call at
the very edge is faked, plus one group that runs the real `requests` library
against a throw-away local HTTP server):

  1. Backend choice: SEARCH_BACKEND picks the provider; unset or unknown means
     the default (legacy: Tavily then Exa) so merging PV-05 changes nothing by
     itself; PV-18 flips DEFAULT_SEARCH_BACKEND.
  2. Routing: "perplexity" calls Perplexity ONLY (no Tavily/Exa, not even when
     Perplexity returns nothing); "legacy" never touches Perplexity. The query
     is stripped and cut to MAX_QUERY_CHARS in both modes.
  3. Request shape: URL, Bearer header, body keys, domain filter, max_results
     range. No `model`/`messages`, no key in the body.
  4. Response shape: exactly {"url", "snippet", "title"}; entries without a url
     are skipped; missing fields become "".
  5. Failures never raise: 400/401/402/403/other 4xx are not retried (401/402/403
     are logged at error level), 429/5xx/timeout/connection errors get up to 3
     attempts (1 s, 2 s waits, Retry-After honoured up to 10 s), bad JSON and a
     missing key give [].
  6. Usage logging only on a 200, as ("perplexity", "PERPLEXITY_API_KEY").
  7. The key value never reaches a log line.
  8. Wire level: the real `requests` library against a local server.

Run standalone:
    python -m pytest tests/unit/test_web_search_perplexity.py -v
"""
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import MagicMock

import pytest
import requests

import utils.web_search as ws
from eo import model_catalog

# tests/conftest.py replaces utils.web_search.search with a mock for every test
# (autouse), so keep the real function from import time, which is before any
# fixture runs.
real_search = ws.search
assert not isinstance(real_search, MagicMock), "collected after the web_search mock was installed"

# Deliberately low-entropy (gitleaks' generic-key rule flags random-looking strings).
KEY_VALUE = "dummy-search-key-" + "a" * 20
TODAY = date.today().isoformat()


# ---------------------------------------------------------------------------
# 0. Shared fakes.
# ---------------------------------------------------------------------------

class FakeResponse:
    def __init__(self, status=200, body=None, headers=None, text=None, bad_json=False):
        self.status_code = status
        self._body = body
        self.headers = headers or {}
        self._bad_json = bad_json
        self.text = text if text is not None else json.dumps(body)

    def json(self):
        if self._bad_json:
            raise ValueError("not json")
        return self._body

    def raise_for_status(self):  # the legacy Tavily/Exa code calls this
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code}")


def _ok(results=None):
    return FakeResponse(200, {"id": "req-1", "results": results if results is not None else []})


def _item(n=1, **extra):
    item = {"title": f"Title {n}", "url": f"https://example.com/{n}", "snippet": f"Snippet {n}",
            "date": "2026-12-01", "last_updated": "2026-12-05"}
    item.update(extra)
    return item


class FakePost:
    """Stands in for requests.post: one scripted item per call (a response, or
    an exception to raise); records every call."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []
        self._lock = threading.Lock()

    def __call__(self, url, **kwargs):
        with self._lock:
            self.calls.append({"url": url, **kwargs})
            if not self.script:
                raise AssertionError(f"requests.post called {len(self.calls)} times; "
                                     f"the test scripted fewer")
            item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


@pytest.fixture
def env(monkeypatch):
    """Perplexity selected, a key present, no sleeping, usage logging recorded."""
    monkeypatch.setenv("SEARCH_BACKEND", "perplexity")
    monkeypatch.setenv("PERPLEXITY_API_KEY", KEY_VALUE)
    monkeypatch.setattr(ws, "_warned_once", set())
    sleeps, logged = [], []
    monkeypatch.setattr(ws.time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(ws, "log_usage", lambda *a, **k: logged.append((a, k)))
    return {"sleeps": sleeps, "logged": logged}


def _post(monkeypatch, *script):
    fake = FakePost(script)
    monkeypatch.setattr(ws.requests, "post", fake)
    return fake


# ---------------------------------------------------------------------------
# 1. Backend choice.
# ---------------------------------------------------------------------------

def test_the_default_backend_is_perplexity_since_pv18():
    assert ws.DEFAULT_SEARCH_BACKEND == "perplexity"


def test_unset_backend_is_the_default(monkeypatch):
    monkeypatch.delenv("SEARCH_BACKEND", raising=False)
    assert ws._search_backend() == ws.DEFAULT_SEARCH_BACKEND


@pytest.mark.parametrize("value, expected", [
    ("perplexity", "perplexity"),
    ("PERPLEXITY", "perplexity"),
    ("  Perplexity \n", "perplexity"),
    ("legacy", "legacy"),
    ("LEGACY", "legacy"),
    ("", "legacy"),
    ("   ", "legacy"),
])
def test_backend_values(monkeypatch, value, expected):
    monkeypatch.setattr(ws, "DEFAULT_SEARCH_BACKEND", "legacy")
    monkeypatch.setenv("SEARCH_BACKEND", value)
    assert ws._search_backend() == expected


def test_an_unknown_backend_falls_back_to_the_default_and_warns_once(monkeypatch, capsys):
    monkeypatch.setattr(ws, "_warned_once", set())
    monkeypatch.setenv("SEARCH_BACKEND", "bing")
    assert ws._search_backend() == ws.DEFAULT_SEARCH_BACKEND
    assert ws._search_backend() == ws.DEFAULT_SEARCH_BACKEND
    out = capsys.readouterr().out
    assert out.count("'bing'") == 1


def test_the_default_is_what_an_unset_variable_selects(monkeypatch):
    """An unset SEARCH_BACKEND follows the constant, whatever it is (PV-18 set it to perplexity)."""
    monkeypatch.delenv("SEARCH_BACKEND", raising=False)
    monkeypatch.setattr(ws, "DEFAULT_SEARCH_BACKEND", "legacy")
    assert ws._search_backend() == "legacy"
    monkeypatch.setattr(ws, "DEFAULT_SEARCH_BACKEND", "perplexity")
    assert ws._search_backend() == "perplexity"


# ---------------------------------------------------------------------------
# 2. Routing inside search().
# ---------------------------------------------------------------------------

@pytest.fixture
def spies(monkeypatch):
    calls = {"perplexity": [], "tavily": [], "exa": []}
    results = {"perplexity": [{"url": "p", "snippet": "", "title": ""}],
               "tavily": [{"url": "t", "snippet": "", "title": ""}],
               "exa": [{"url": "e", "snippet": "", "title": ""}]}

    def make(name):
        def spy(*args):
            calls[name].append(args)
            return results[name]
        return spy

    monkeypatch.setattr(ws, "_search_perplexity", make("perplexity"))
    monkeypatch.setattr(ws, "_search_tavily", make("tavily"))
    monkeypatch.setattr(ws, "_search_exa", make("exa"))
    return {"calls": calls, "results": results}


def test_perplexity_mode_calls_only_perplexity(monkeypatch, spies):
    monkeypatch.setenv("SEARCH_BACKEND", "perplexity")
    out = real_search("q", domains=["a.com"], max_results=5, agent_name="A")
    assert out == spies["results"]["perplexity"]
    assert spies["calls"]["perplexity"] == [("q", ["a.com"], 5, "A")]
    assert spies["calls"]["tavily"] == [] and spies["calls"]["exa"] == []


def test_perplexity_mode_does_not_fall_through_on_an_empty_answer(monkeypatch, spies):
    monkeypatch.setenv("SEARCH_BACKEND", "perplexity")
    spies["results"]["perplexity"] = []
    assert real_search("q") == []
    assert spies["calls"]["tavily"] == [] and spies["calls"]["exa"] == []


def test_legacy_mode_never_calls_perplexity(monkeypatch, spies):
    monkeypatch.setenv("SEARCH_BACKEND", "legacy")
    assert real_search("q")[0]["url"] == "t"
    assert spies["calls"]["perplexity"] == []
    assert spies["calls"]["exa"] == []


def test_legacy_mode_still_falls_through_to_exa(monkeypatch, spies):
    monkeypatch.setenv("SEARCH_BACKEND", "legacy")
    spies["results"]["tavily"] = []
    assert real_search("q")[0]["url"] == "e"
    assert spies["calls"]["perplexity"] == []


def test_the_unset_default_is_perplexity_since_pv18(monkeypatch, spies):
    monkeypatch.delenv("SEARCH_BACKEND", raising=False)
    real_search("q")
    assert len(spies["calls"]["perplexity"]) == 1
    assert spies["calls"]["tavily"] == []


@pytest.mark.parametrize("mode", ["perplexity", "legacy"])
def test_the_query_is_stripped_and_cut_in_every_mode(monkeypatch, spies, mode):
    monkeypatch.setenv("SEARCH_BACKEND", mode)
    real_search("  " + "x" * 1000 + "  ")
    name = "perplexity" if mode == "perplexity" else "tavily"
    sent = spies["calls"][name][0][0]
    assert sent == "x" * ws.MAX_QUERY_CHARS


@pytest.mark.parametrize("mode", ["perplexity", "legacy"])
def test_a_none_query_is_an_empty_string(monkeypatch, spies, mode):
    monkeypatch.setenv("SEARCH_BACKEND", mode)
    real_search(None)
    name = "perplexity" if mode == "perplexity" else "tavily"
    assert spies["calls"][name][0][0] == ""


def test_the_public_signature_is_unchanged():
    import inspect
    sig = inspect.signature(real_search)
    assert list(sig.parameters) == ["query", "domains", "max_results", "agent_name"]
    assert sig.parameters["max_results"].default == 3
    assert sig.parameters["agent_name"].default == "web_search"


# ---------------------------------------------------------------------------
# 3. Request shape.
# ---------------------------------------------------------------------------

def test_request_url_headers_body_and_timeout(env, monkeypatch):
    fake = _post(monkeypatch, _ok([_item()]))
    real_search("battery recycling", max_results=5)
    call = fake.calls[0]
    assert call["url"] == "https://api.perplexity.ai/search"
    assert call["headers"] == {"Authorization": f"Bearer {KEY_VALUE}",
                               "Content-Type": "application/json"}
    assert call["json"] == {"query": "battery recycling", "max_results": 5}
    assert call["timeout"] == ws.REQUEST_TIMEOUT


def test_the_key_is_in_the_header_only(env, monkeypatch):
    fake = _post(monkeypatch, _ok())
    real_search("q")
    call = fake.calls[0]
    assert KEY_VALUE not in json.dumps(call["json"])
    assert "api_key" not in call["json"]
    assert "model" not in call["json"] and "messages" not in call["json"]


def test_no_domain_filter_when_no_domains(env, monkeypatch):
    fake = _post(monkeypatch, _ok(), _ok())
    real_search("q")
    real_search("q", domains=[])
    assert all("search_domain_filter" not in c["json"] for c in fake.calls)


def test_domains_go_in_as_one_include_list(env, monkeypatch):
    fake = _post(monkeypatch, _ok())
    real_search("q", domains=["reddit.com", "news.ycombinator.com"])
    assert fake.calls[0]["json"]["search_domain_filter"] == ["reddit.com", "news.ycombinator.com"]


def test_a_single_domain_like_part_price_finder_sends_one_entry(env, monkeypatch):
    fake = _post(monkeypatch, _ok())
    real_search("LM317 price", domains=["digikey.com"])
    assert fake.calls[0]["json"]["search_domain_filter"] == ["digikey.com"]


@pytest.mark.parametrize("domains, expected", [
    ([" a.com ", "a.com", "", "   ", None, 5, "b.com"], ["a.com", "b.com"]),
    (["Reddit.COM", "reddit.com"], ["reddit.com"]),     # lower-cased, then de-duplicated
    (["-spam.com", "ok.com"], ["ok.com"]),              # a "-" entry would make it a deny-list
    (None, []),
    ([], []),
])
def test_domain_filter_normalisation(domains, expected):
    assert ws._perplexity_domain_filter(domains) == expected


def test_domain_filter_is_truncated_to_20():
    many = [f"d{i}.com" for i in range(50)]
    out = ws._perplexity_domain_filter(many)
    assert len(out) == ws.PERPLEXITY_MAX_DOMAINS == 20
    assert out == many[:20]


def test_domains_are_forwarded_and_truncated_to_20_in_the_request(env, monkeypatch):
    fake = _post(monkeypatch, _ok())
    many = [f"d{i}.com" for i in range(30)]
    real_search("q", domains=many)
    assert fake.calls[0]["json"]["search_domain_filter"] == many[:20]


@pytest.mark.parametrize("domains", [["reddit.com"], ["a.com", "b.com"], [f"d{i}.com" for i in range(30)]])
def test_the_request_is_never_a_mixed_or_deny_list(env, monkeypatch, domains):
    fake = _post(monkeypatch, _ok())
    real_search("q", domains=domains + ["-excluded.com"])
    assert not any(d.startswith("-") for d in fake.calls[0]["json"]["search_domain_filter"])


@pytest.mark.parametrize("given, expected", [
    (3, 3), (1, 1), (20, 20), (21, 20), (500, 20),
    (0, 3), (-4, 3), (None, 3), ("7", 7), ("many", 3), (2.9, 2), (True, 1),
])
def test_max_results_is_kept_inside_the_api_range(given, expected):
    assert ws._perplexity_max_results(given) == expected


def test_max_results_reaches_the_request(env, monkeypatch):
    fake = _post(monkeypatch, _ok(), _ok())
    real_search("q", max_results=50)
    real_search("q")
    assert fake.calls[0]["json"]["max_results"] == 20
    assert fake.calls[1]["json"]["max_results"] == 3


def test_an_empty_query_makes_no_request(env, monkeypatch):
    fake = _post(monkeypatch)
    assert real_search("   ") == []
    assert real_search(None) == []
    assert fake.calls == []


# ---------------------------------------------------------------------------
# 4. Response shape.
# ---------------------------------------------------------------------------

def test_results_have_exactly_url_snippet_and_title(env, monkeypatch):
    _post(monkeypatch, _ok([_item(1), _item(2)]))
    out = real_search("q", max_results=5)
    assert out == [
        {"url": "https://example.com/1", "snippet": "Snippet 1", "title": "Title 1"},
        {"url": "https://example.com/2", "snippet": "Snippet 2", "title": "Title 2"},
    ]


def test_the_order_of_the_api_is_kept(env, monkeypatch):
    _post(monkeypatch, _ok([_item(3), _item(1), _item(2)]))
    assert [r["url"][-1] for r in real_search("q", max_results=5)] == ["3", "1", "2"]


def test_missing_snippet_and_title_become_empty_strings(env, monkeypatch):
    _post(monkeypatch, _ok([{"url": "https://a.com"}, {"url": "https://b.com", "snippet": None, "title": None}]))
    assert real_search("q", max_results=5) == [
        {"url": "https://a.com", "snippet": "", "title": ""},
        {"url": "https://b.com", "snippet": "", "title": ""},
    ]


def test_entries_without_a_usable_url_are_skipped(env, monkeypatch):
    _post(monkeypatch, _ok([
        {"title": "no url"}, {"url": ""}, {"url": "   "}, {"url": None}, {"url": 5},
        "not a dict", None, _item(9),
    ]))
    out = real_search("q", max_results=10)
    assert [r["url"] for r in out] == ["https://example.com/9"]


def test_more_results_than_asked_are_cut(env, monkeypatch):
    _post(monkeypatch, _ok([_item(n) for n in range(1, 8)]))
    assert len(real_search("q", max_results=3)) == 3


def test_no_results_is_an_empty_list(env, monkeypatch):
    _post(monkeypatch, _ok([]))
    assert real_search("q") == []


@pytest.mark.parametrize("body", [{}, {"results": None}, {"results": "x"}, {"results": {"a": 1}}, [], "text", None])
def test_a_malformed_200_body_is_an_empty_list(env, monkeypatch, body):
    _post(monkeypatch, FakeResponse(200, body))
    assert real_search("q") == []


def test_a_200_that_is_not_json_is_an_empty_list(env, monkeypatch):
    _post(monkeypatch, FakeResponse(200, bad_json=True, text="<html>"))
    assert real_search("q") == []


def test_results_work_in_the_shape_the_callers_read(env, monkeypatch):
    """web_researcher reads r["url"], r.get("snippet"), r.get("title");
    part_price_finder and component_spec_lookup read r["url"] / r["snippet"]."""
    _post(monkeypatch, _ok([_item(1)]))
    (r,) = real_search("q")
    assert r["url"] and r["snippet"] and r["title"]
    assert set(r) == {"url", "snippet", "title"}


# ---------------------------------------------------------------------------
# 5. Failures never raise.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("status", [400, 401, 402, 403, 404, 422])
def test_a_client_error_is_not_retried(env, monkeypatch, status):
    fake = _post(monkeypatch, FakeResponse(status, {"error": {"message": "nope", "type": "x", "code": status}}))
    assert real_search("q") == []
    assert len(fake.calls) == 1
    assert env["sleeps"] == []
    assert env["logged"] == []


@pytest.mark.parametrize("status", [400, 401, 402, 403])
def test_a_rejection_logs_the_status_and_the_first_300_characters_of_the_body(env, monkeypatch, capsys, status):
    body = "E" * 500
    _post(monkeypatch, FakeResponse(status, {}, text=body))
    real_search("q")
    out = capsys.readouterr().out
    assert str(status) in out
    assert "E" * 300 in out and "E" * 301 not in out


@pytest.mark.parametrize("status, at_error_level", [(400, False), (401, True), (402, True), (403, True)])
def test_auth_and_billing_failures_are_logged_at_error_level(env, monkeypatch, caplog, status, at_error_level):
    import logging
    _post(monkeypatch, FakeResponse(status, {}, text="denied"))
    with caplog.at_level(logging.DEBUG, logger="utils.web_search"):
        real_search("q")
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR and r.name == "utils.web_search"]
    assert bool(errors) is at_error_level
    if errors:
        assert str(status) in errors[0].getMessage()
        assert KEY_VALUE not in errors[0].getMessage()


@pytest.mark.parametrize("status", [429, 500, 502, 503, 529])
def test_a_retryable_status_then_success(env, monkeypatch, status):
    fake = _post(monkeypatch, FakeResponse(status, {}), _ok([_item()]))
    out = real_search("q")
    assert [r["url"] for r in out] == ["https://example.com/1"]
    assert len(fake.calls) == 2
    assert env["sleeps"] == [1.0]
    assert len(env["logged"]) == 1          # only the 200 is logged


def test_429_then_200_succeeds(env, monkeypatch):
    fake = _post(monkeypatch, FakeResponse(429, {}), _ok([_item()]))
    assert len(real_search("q")) == 1
    assert len(fake.calls) == 2


@pytest.mark.parametrize("status", [429, 500, 503])
def test_a_retryable_status_three_times_is_an_empty_list_after_exactly_three_requests(env, monkeypatch, status):
    fake = _post(monkeypatch, *[FakeResponse(status, {})] * 3)
    assert real_search("q") == []
    assert len(fake.calls) == 3
    assert env["sleeps"] == [1.0, 2.0]      # 1 s, then 2 s; no sleep after the last attempt
    assert env["logged"] == []


def test_the_third_attempt_can_still_succeed(env, monkeypatch):
    fake = _post(monkeypatch, FakeResponse(500, {}), FakeResponse(502, {}), _ok([_item()]))
    assert len(real_search("q")) == 1
    assert len(fake.calls) == 3
    assert env["sleeps"] == [1.0, 2.0]
    assert len(env["logged"]) == 1


@pytest.mark.parametrize("exc", [requests.Timeout("slow"), requests.ConnectionError("down"),
                                 requests.exceptions.ConnectTimeout("t"), requests.exceptions.ReadTimeout("r"),
                                 requests.RequestException("generic"), requests.exceptions.ChunkedEncodingError("c")])
def test_a_request_exception_is_retried(env, monkeypatch, exc):
    fake = _post(monkeypatch, exc, _ok([_item()]))
    assert len(real_search("q")) == 1
    assert len(fake.calls) == 2
    assert env["sleeps"] == [1.0]


def test_three_request_exceptions_in_a_row_are_an_empty_list(env, monkeypatch):
    fake = _post(monkeypatch, requests.Timeout("1"), requests.Timeout("2"), requests.Timeout("3"))
    assert real_search("q") == []
    assert len(fake.calls) == 3
    assert env["sleeps"] == [1.0, 2.0]
    assert env["logged"] == []


def test_any_other_exception_is_not_retried_and_not_raised(env, monkeypatch):
    fake = _post(monkeypatch, ValueError("our own bug"))
    assert real_search("q") == []
    assert len(fake.calls) == 1


@pytest.mark.parametrize("retry_after, expected", [
    ("2", 2.0), ("0", 0.0), ("0.5", 0.5), ("10", 10.0),
    ("60", ws._PERPLEXITY_RETRY_AFTER_CAP_S),     # capped at 10 s
    ("soon", 1.0),                                # not a number: the 1 s step
    ("-3", 1.0),
    ("nan", 1.0),
    (None, 1.0),
])
def test_retry_after_is_honoured_but_capped(env, monkeypatch, retry_after, expected):
    headers = {} if retry_after is None else {"Retry-After": retry_after}
    _post(monkeypatch, FakeResponse(429, {}, headers=headers), _ok())
    real_search("q")
    assert env["sleeps"] == [expected]


def test_the_retry_after_cap_is_ten_seconds():
    assert ws._PERPLEXITY_RETRY_AFTER_CAP_S == 10.0


def test_a_5xx_with_retry_after_also_honours_it(env, monkeypatch):
    _post(monkeypatch, FakeResponse(503, {}, headers={"Retry-After": "4"}), _ok())
    real_search("q")
    assert env["sleeps"] == [4.0]


def test_search_never_raises_whatever_the_edge_does(env, monkeypatch):
    for item in (RuntimeError("x"), OSError("y"), KeyError("z"), requests.RequestException("w")):
        _post(monkeypatch, item, item, item)
        assert real_search("q") == []


# ---------------------------------------------------------------------------
# 6. Missing key.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("value", [None, "", "   "])
def test_no_key_means_no_request_and_an_empty_list(env, monkeypatch, value):
    if value is None:
        monkeypatch.delenv("PERPLEXITY_API_KEY", raising=False)
    else:
        monkeypatch.setenv("PERPLEXITY_API_KEY", value)
    fake = _post(monkeypatch)
    assert real_search("q") == []
    assert fake.calls == []
    assert env["logged"] == []


def test_a_missing_key_is_reported_once(env, monkeypatch, capsys):
    monkeypatch.delenv("PERPLEXITY_API_KEY", raising=False)
    for _ in range(3):
        real_search("q")
    out = capsys.readouterr().out
    assert out.count("PERPLEXITY_API_KEY is not set") == 1


def test_a_missing_key_does_not_fall_back_to_tavily_or_exa(env, monkeypatch):
    monkeypatch.delenv("PERPLEXITY_API_KEY", raising=False)
    monkeypatch.setenv("TAVILY_API_KEY", "t")
    monkeypatch.setenv("EXA_API_KEY", "e")
    fake = _post(monkeypatch)
    assert real_search("q") == []
    assert fake.calls == []


def test_the_key_comes_from_the_catalog_reader(env, monkeypatch):
    seen = []
    monkeypatch.setattr(ws._model_catalog, "perplexity_key", lambda: seen.append(1) or "from-catalog")
    fake = _post(monkeypatch, _ok())
    real_search("q")
    assert seen == [1]
    assert fake.calls[0]["headers"]["Authorization"] == "Bearer from-catalog"


def test_the_key_name_is_the_catalogs():
    assert model_catalog.PERPLEXITY_KEY_ENV == "PERPLEXITY_API_KEY"


def test_the_dev_key_switch_does_not_change_the_search_key(env, monkeypatch):
    monkeypatch.setenv("MINIME_USE_DEV_KEYS", "1")
    fake = _post(monkeypatch, _ok())
    real_search("q")
    assert fake.calls[0]["headers"]["Authorization"] == f"Bearer {KEY_VALUE}"


# ---------------------------------------------------------------------------
# 7. Usage logging.
# ---------------------------------------------------------------------------

def test_a_200_is_logged_once_as_perplexity(env, monkeypatch):
    _post(monkeypatch, _ok([_item()]))
    real_search("q", agent_name="web_researcher")
    assert env["logged"] == [(("perplexity", "PERPLEXITY_API_KEY"),
                              {"tokens": None, "agent_name": "web_researcher"})]


def test_a_200_with_no_results_is_still_logged(env, monkeypatch):
    """Perplexity bills a successful request whether or not it found anything."""
    _post(monkeypatch, _ok([]))
    real_search("q")
    assert len(env["logged"]) == 1


def test_a_200_with_a_broken_body_is_still_logged(env, monkeypatch):
    _post(monkeypatch, FakeResponse(200, bad_json=True, text="x"))
    real_search("q")
    assert len(env["logged"]) == 1


def test_a_retry_that_succeeds_is_logged_once_not_twice(env, monkeypatch):
    _post(monkeypatch, FakeResponse(429, {}), _ok([_item()]))
    real_search("q")
    assert len(env["logged"]) == 1


def test_the_default_agent_name_is_passed_through(env, monkeypatch):
    _post(monkeypatch, _ok())
    real_search("q")
    assert env["logged"][0][1]["agent_name"] == "web_search"


def test_the_real_log_usage_writes_the_daily_record(monkeypatch):
    """With the real log_usage() (fake bus from conftest): one request on
    usage:perplexity:PERPLEXITY_API_KEY:<today>, no tokens."""
    from memory.bus import read as bus_read
    from utils import llm_client
    monkeypatch.setenv("SEARCH_BACKEND", "perplexity")
    monkeypatch.setenv("PERPLEXITY_API_KEY", KEY_VALUE)
    monkeypatch.setattr(llm_client, "emit_event", lambda *a, **k: True)
    _post(monkeypatch, _ok([_item()]), _ok([_item()]))
    real_search("q")
    real_search("q")
    record = bus_read(f"usage:perplexity:PERPLEXITY_API_KEY:{TODAY}")
    assert record["requests"] == 2
    assert "tokens" not in record or not record["tokens"]


# ---------------------------------------------------------------------------
# 8. The key never reaches a log line.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("script", [
    [FakeResponse(401, {"error": {"message": "bad key"}}, text='{"error": "bad key"}')],
    [FakeResponse(429, {}), FakeResponse(429, {}), FakeResponse(429, {})],
    [requests.Timeout("slow"), requests.ConnectionError("down"), requests.Timeout("again")],
    [RuntimeError("boom")],
    [FakeResponse(200, bad_json=True, text="x")],
])
def test_the_key_value_is_never_printed(env, monkeypatch, capsys, script):
    _post(monkeypatch, *script)
    real_search("q")
    captured = capsys.readouterr()
    assert KEY_VALUE not in captured.out + captured.err


def test_the_missing_key_warning_names_the_variable_not_a_value(env, monkeypatch, capsys):
    monkeypatch.delenv("PERPLEXITY_API_KEY", raising=False)
    real_search("q")
    assert "PERPLEXITY_API_KEY" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# 9. Concurrency: part_price_finder fans out one call per vendor in threads.
# ---------------------------------------------------------------------------

def test_six_parallel_searches_each_get_their_own_answer(env, monkeypatch):
    vendors = [f"vendor{i}.com" for i in range(6)]

    def fake_post(url, **kwargs):
        (domain,) = kwargs["json"]["search_domain_filter"]
        return _ok([{"url": f"https://{domain}/p", "snippet": domain, "title": domain}])

    monkeypatch.setattr(ws.requests, "post", fake_post)
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda d: real_search("LM317 price", domains=[d]), vendors))
    assert [r[0]["snippet"] for r in results] == vendors


# ---------------------------------------------------------------------------
# 10. Legacy path is untouched.
# ---------------------------------------------------------------------------

def test_legacy_tavily_request_is_unchanged(monkeypatch):
    monkeypatch.setenv("SEARCH_BACKEND", "legacy")
    for name in [n for n in list(__import__("os").environ) if n.startswith("TAVILY_API_KEY")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("TAVILY_API_KEY", "tav")
    monkeypatch.setattr(ws, "log_usage", lambda *a, **k: None)
    fake = _post(monkeypatch, FakeResponse(200, {"results": [{"url": "https://t.com", "content": "c", "title": "T"}]}))
    out = real_search("q", domains=["a.com"], max_results=4)
    assert out == [{"url": "https://t.com", "snippet": "c", "title": "T"}]
    call = fake.calls[0]
    assert call["url"] == ws.TAVILY_URL
    assert call["json"] == {"api_key": "tav", "query": "q", "max_results": 4,
                            "include_raw_content": False, "include_domains": ["a.com"]}


def test_legacy_exa_request_is_unchanged(monkeypatch):
    monkeypatch.setenv("SEARCH_BACKEND", "legacy")
    for name in [n for n in list(__import__("os").environ) if n.startswith("TAVILY_API_KEY")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("EXA_API_KEY", "exa")
    monkeypatch.setattr(ws, "log_usage", lambda *a, **k: None)
    fake = _post(monkeypatch, FakeResponse(200, {"results": [{"url": "https://e.com", "highlights": ["h1", "h2"], "title": "E"}]}))
    out = real_search("q", max_results=2)
    assert out == [{"url": "https://e.com", "snippet": "h1 h2", "title": "E"}]
    assert fake.calls[0]["url"] == ws.EXA_URL
    assert fake.calls[0]["headers"]["Authorization"] == "Bearer exa"


# ---------------------------------------------------------------------------
# 11. Wire level: the REAL `requests` library against a local HTTP server.
# ---------------------------------------------------------------------------

class _Recorder:
    def __init__(self):
        self.requests = []
        self.responses = []   # (status, headers, body-bytes), consumed in order


@pytest.fixture
def server(monkeypatch):
    rec = _Recorder()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            rec.requests.append({"path": self.path, "headers": dict(self.headers),
                                 "body": json.loads(self.rfile.read(length))})
            status, headers, body = rec.responses.pop(0)
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    monkeypatch.setattr(ws, "PERPLEXITY_URL", f"http://127.0.0.1:{httpd.server_address[1]}/search")
    yield rec
    httpd.shutdown()
    httpd.server_close()


def _body(results):
    return json.dumps({"id": "req-1", "results": results}).encode()


def test_wire_request_and_response(env, server):
    server.responses.append((200, {"Content-Type": "application/json"}, _body([_item(1), _item(2)])))
    out = real_search("wire query", domains=["example.com"], max_results=2, agent_name="wire")
    assert [r["url"] for r in out] == ["https://example.com/1", "https://example.com/2"]
    sent = server.requests[0]
    assert sent["path"] == "/search"
    assert sent["headers"]["Authorization"] == f"Bearer {KEY_VALUE}"
    assert sent["headers"]["Content-Type"] == "application/json"
    assert sent["body"] == {"query": "wire query", "max_results": 2,
                            "search_domain_filter": ["example.com"]}
    assert len(env["logged"]) == 1


def test_wire_non_ascii_query_survives(env, server):
    server.responses.append((200, {"Content-Type": "application/json"}, _body([])))
    real_search("Übergangswiderstand 抵抗 ≤ 5 mΩ")
    assert server.requests[0]["body"]["query"] == "Übergangswiderstand 抵抗 ≤ 5 mΩ"


def test_wire_a_429_with_retry_after_is_retried(env, server):
    server.responses.append((429, {"Retry-After": "2", "Content-Type": "application/json"},
                             json.dumps({"error": {"message": "slow down", "type": "rate_limit", "code": 429}}).encode()))
    server.responses.append((200, {"Content-Type": "application/json"}, _body([_item()])))
    out = real_search("q")
    assert len(out) == 1
    assert len(server.requests) == 2
    assert env["sleeps"] == [2.0]


def test_wire_a_401_is_not_retried(env, server):
    server.responses.append((401, {"Content-Type": "application/json"},
                             json.dumps({"error": {"message": "invalid", "type": "invalid_api_key", "code": 401}}).encode()))
    assert real_search("q") == []
    assert len(server.requests) == 1
    assert env["logged"] == []


def test_wire_a_dead_server_is_an_empty_list(env, monkeypatch):
    # Nothing listens on port 1: a real connection error, retried to 3 attempts, no raise.
    monkeypatch.setattr(ws, "PERPLEXITY_URL", "http://127.0.0.1:1/search")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    assert real_search("q") == []
    assert env["sleeps"] == [1.0, 2.0]
