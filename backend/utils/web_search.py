"""
utils/web_search.py — shared web-search core, extracted out of
agents/part_price_finder.py's original _search_tavily()/_search_brave()
pair (task 13a).

PROVIDER NOTE: Brave's free-tier Search API has been discontinued -- there
is no free key to request any more, so the Brave branch part_price_finder
used to fall back to (_search_brave(), BRAVE_URL, the BRAVE_API_KEY env
var) is dropped entirely, not ported. Exa (EXA_API_KEY) was added as the
fallback provider instead -- see _search_exa() below.

search(query, domains=None, max_results=3) -> list[{"url", "snippet", "title"}]

Provider order: Tavily first, Exa only if Tavily returns nothing (missing
key, request failure, or a real "no results" response all look the same
from search()'s point of view -- an empty list -- so all three fall
through to Exa the same way). This is the same "walk an ordered list,
only fall through on failure" shape as utils/llm_client.py's per-agent
CHAIN, just not exposed as a caller-supplied parameter: every current
caller wants "best available free search," not a specific provider.

Domain scoping: pass the FULL list in `domains` for a single call -- both
providers' domain-filter params take a list natively (Tavily:
include_domains, Exa: includeDomains), so a fixed research scope (e.g.
Reddit + a couple of forums) should go in as one call, one list.
part_price_finder.py is the one exception: it checks a fixed per-vendor
allowlist one BD_VENDOR_DOMAINS entry at a time (so it can report which
specific vendor a listing came from), and does that by calling
search(query, domains=[single_domain]) in its own loop -- that looping is
part_price_finder's own choice, not this module's.

PV-05 -- Perplexity behind the same search() (provider consolidation guide,
PD-7: Perplexity becomes the only search provider). The signature and the
return shape do not change; only which provider answers does, chosen by the
SEARCH_BACKEND environment variable:

    perplexity  The DEFAULT since PV-18. Perplexity's Search API (POST
                https://api.perplexity.ai/search), key PERPLEXITY_API_KEY, read
                through eo/model_catalog.py. It is the ONLY provider in this
                mode: no fall-through to Tavily or Exa, and a missing key gives
                an empty list and one warning.
    legacy      The rollback (SEARCH_BACKEND=legacy): Tavily first, Exa if Tavily
                returns nothing (the code above, untouched). Needs the retired
                TAVILY_API_KEY* / EXA_API_KEY names; both go in PV-20.

An unset or empty SEARCH_BACKEND means the default; an unknown value is
reported once and also means the default. The Tavily/Exa code and its keys
stay until the rollback paths are removed (PV-20).
"""
import logging
import os
import time

import requests

from utils.llm_client import log_usage

from datetime import UTC, datetime

from eo import model_catalog as _model_catalog  # PV-05: perplexity_key(), the one reader of the key name
from memory.bus import read as bus_read
from memory.bus import write as bus_write

TAVILY_URL = "https://api.tavily.com/search"
EXA_URL = "https://api.exa.ai/search"
PERPLEXITY_URL = "https://api.perplexity.ai/search"
REQUEST_TIMEOUT = 12

# PV-05: which provider search() uses. See the module docstring.
SEARCH_BACKEND_ENV = "SEARCH_BACKEND"
BACKEND_LEGACY = "legacy"
BACKEND_PERPLEXITY = "perplexity"
_BACKENDS = (BACKEND_LEGACY, BACKEND_PERPLEXITY)
DEFAULT_SEARCH_BACKEND = BACKEND_PERPLEXITY  # PV-18 flipped this (it was BACKEND_LEGACY); SEARCH_BACKEND=legacy is the rollback until PV-20


# Audit fix 2026-09-25: Tavily rejects queries beyond a few hundred
# characters with a 400 -- every caller upstream of here (e.g.
# eo/skill_library.py used to hand this the entire grounded prompt) got that
# 400 identically on all 10 configured keys, one request each, before ever
# reaching Exa. Truncating once, here, protects every current and future
# caller regardless of what it passes in.
MAX_QUERY_CHARS = 400


def search(query: str, domains: list[str] | None = None, max_results: int = 3,
           agent_name: str = "web_search") -> list[dict]:
    """Returns [{"url", "snippet", "title"}, ...]. Empty list only if BOTH
    providers come back empty (missing key, request failure, or a
    genuine no-results response) -- or, with SEARCH_BACKEND=perplexity
    (PV-05), if Perplexity alone does -- every current caller already treats
    "no results" as a normal, non-fatal outcome (see
    part_price_finder.py's `if not snippets` branch), so this never
    raises.

    `agent_name` is passed straight through to log_usage() so the usage
    dashboard attributes the call to whichever agent made it, rather
    than lumping every caller's search usage under one label.
    """
    query = (query or "").strip()[:MAX_QUERY_CHARS]
    if _search_backend() == BACKEND_PERPLEXITY:
        # PV-05: the only provider in this mode -- no Tavily/Exa fall-through.
        return _search_perplexity(query, domains, max_results, agent_name)
    results = _search_tavily(query, domains, max_results, agent_name)
    if results:
        return results
    return _search_exa(query, domains, max_results, agent_name)


# Patch T1: Tavily's plan quota (HTTP 432, "This request exceeds your
# plan's set usage limit") is monthly, not a short window -- retrying
# the SAME key later today never helps. Rotate through every
# TAVILY_API_KEY* env var configured (same naming convention this
# codebase already uses for GROQ_API_KEY_6.._14 / GEMINI_API_KEY_2.._18),
# and remember which keys are capped for a while so we don't waste a
# request re-discovering the same dead-for-the-month key every call.
_TAVILY_COOLDOWN_SECONDS = 6 * 3600  # cheap to re-check a few times/day if a key resets


def _tavily_key_env_names() -> list[str]:
    names = ["TAVILY_API_KEY"]
    i = 2
    while os.environ.get(f"TAVILY_API_KEY_{i}"):
        names.append(f"TAVILY_API_KEY_{i}")
        i += 1
    return names


def _tavily_key_cooling_down(key_env: str) -> bool:
    until = bus_read(f"cooldown_until:tavily:{key_env}", default=0)
    return bool(until) and datetime.now(UTC).timestamp() < until


def _set_tavily_cooldown(key_env: str) -> None:
    try:
        bus_write(f"cooldown_until:tavily:{key_env}",
                  datetime.now(UTC).timestamp() + _TAVILY_COOLDOWN_SECONDS)
    except Exception as write_exc:
        print(f"  [web_search] tavily cooldown write failed (non-fatal): {write_exc}")


def _search_tavily(query: str, domains: list[str] | None, max_results: int,
                    agent_name: str) -> list[dict]:
    for key_env in _tavily_key_env_names():
        if _tavily_key_cooling_down(key_env):
            continue
        key = os.environ.get(key_env)
        if not key:
            continue
        try:
            payload = {
                "api_key": key,
                "query": query,
                "max_results": max_results,
                "include_raw_content": False,
            }
            if domains:
                payload["include_domains"] = domains
            resp = requests.post(TAVILY_URL, json=payload, timeout=REQUEST_TIMEOUT)
            if resp.status_code == 432:
                print(f"  [web_search] Tavily key {key_env} hit its plan "
                      f"usage limit (432) -- cooling it down for "
                      f"{_TAVILY_COOLDOWN_SECONDS // 3600}h and trying the "
                      f"next configured Tavily key, if any.")
                _set_tavily_cooldown(key_env)
                continue
            if resp.status_code == 400:
                # Audit fix 2026-09-25: a 400 means OUR request is malformed
                # (bad payload/query) -- identical for every key, so trying
                # the other 9 just repeats the same failure 9 more times.
                # Log the body once (previously only the generic requests
                # exception text was logged, which never showed WHY) and
                # stop, instead of looping through every configured key.
                print(f"  [web_search] Tavily rejected the request as malformed "
                      f"(400): {resp.text[:300]!r} -- not retrying on other keys, "
                      f"falling back to Exa.")
                return []
            resp.raise_for_status()
            log_usage("tavily", key_env, tokens=None, agent_name=agent_name)
            return [{"url": r["url"], "snippet": r.get("content", ""), "title": r.get("title", "")}
                    for r in resp.json().get("results", [])]
        except Exception as exc:
            print(f"  [web_search] Tavily ({key_env}) failed: {exc}")
            continue
    return []


def _search_exa(query: str, domains: list[str] | None, max_results: int,
                 agent_name: str) -> list[dict]:
    """Raw REST call to Exa's /search endpoint (not the exa_py SDK --
    every other provider in this codebase is a plain requests.post(), and
    pulling in a provider SDK for one function here would be the odd one
    out). Per Exa's own setup guide's "raw retrieval for your own agent"
    pattern: contents.highlights (not top-level text/summary -- those
    only apply on /contents, not /search), type "auto" for the balanced
    default, includeDomains (camelCase; the guide's snake_case examples
    are exa_py-SDK-only, this is the raw JSON body).

    Auth header confirmed against Exa's canonical reference
    (docs.exa.ai/reference/search-api-guide-for-coding-agents, fetched
    directly rather than trusted from the uploaded setup doc, which
    didn't spell out the raw-HTTP header at all): `Authorization: Bearer
    $EXA_API_KEY`, NOT `x-api-key` -- that was this function's first,
    wrong guess and is why the first live call 401'd.
    """
    key = os.environ.get("EXA_API_KEY")
    if not key:
        return []
    try:
        payload = {
            "query": query,
            "type": "auto",
            "numResults": max_results,
            "contents": {"highlights": True},
        }
        if domains:
            payload["includeDomains"] = domains
        resp = requests.post(
            EXA_URL, json=payload, timeout=REQUEST_TIMEOUT,
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        )
        resp.raise_for_status()
        log_usage("exa", "EXA_API_KEY", tokens=None, agent_name=agent_name)
        out = []
        for r in resp.json().get("results", []):
            highlights = r.get("highlights") or []
            out.append({"url": r["url"], "snippet": " ".join(highlights), "title": r.get("title", "")})
        return out
    except Exception as exc:
        print(f"  [web_search] Exa failed: {exc}")
        return []


# ---------------------------------------------------------------------------
# PV-05 -- Perplexity Search API.
#
# Request (guide PV-05, and docs.perplexity.ai/api-reference/search-post read
# on 2026-12-11): POST /search, `Authorization: Bearer <key>`, JSON body
# {"query", "max_results", optional "search_domain_filter"}. max_results is
# 1-20. search_domain_filter is an ALLOW-list unless an entry starts with "-"
# (then it is a deny-list, and one request may not mix the two), so only bare
# include-domains are ever sent. The guide caps the list at 20; the docs page
# says the API accepts more (200), the guide's smaller number is kept.
# Response: {"id", "results": [{"title", "url", "snippet", "date",
# "last_updated"}]}, best first; `date` and `last_updated` are dropped because
# search() has always returned exactly url/snippet/title.
#
# Policy: search() never raises. Up to 3 attempts. A network error, a 429 or a
# 5xx waits 1 s, 2 s (and 4 s if a later attempt is ever added) before the
# next attempt, or the response's Retry-After when it has one (capped at 10 s).
# A 400/401/402/403 (and any other 4xx) is final: the status and the first 300
# characters of the body are logged and [] is returned; 401/402/403 also go to
# the error log because the key is dead or out of credit. A call is logged with
# log_usage() only when Perplexity answered 200 (billed per successful request,
# no token charge, so tokens=None). The key value never appears in any log line.
# ---------------------------------------------------------------------------

_logger = logging.getLogger("utils.web_search")

PERPLEXITY_MAX_RESULTS_CAP = 20          # the API's limit for the default search type
PERPLEXITY_MAX_DOMAINS = 20              # the guide's cap on search_domain_filter
_PERPLEXITY_ATTEMPTS = 3
_PERPLEXITY_BACKOFF_S = (1.0, 2.0, 4.0)  # wait before attempt 2, 3, ... (index = attempt - 1)
_PERPLEXITY_RETRY_AFTER_CAP_S = 10.0     # never wait longer than this for a Retry-After
_PERPLEXITY_ERROR_LOG_STATUSES = (401, 402, 403)   # key dead or out of credit
_DEFAULT_MAX_RESULTS = 3                 # search()'s own default

_warned_once: set = set()


def _warn_once(tag: str, message: str) -> None:
    """Prints `message` the first time `tag` is seen in this process, so a
    misconfiguration is visible without flooding the log on every search."""
    if tag in _warned_once:
        return
    _warned_once.add(tag)
    print(f"  [web_search] {message}")


def _search_backend() -> str:
    """The provider search() uses: SEARCH_BACKEND (case and surrounding
    spaces ignored) when it is a known value, otherwise DEFAULT_SEARCH_BACKEND.
    An unknown value is reported once, never raised."""
    raw = os.environ.get(SEARCH_BACKEND_ENV, "").strip().lower()
    if not raw:
        return DEFAULT_SEARCH_BACKEND
    if raw in _BACKENDS:
        return raw
    _warn_once(f"backend:{raw}",
               f"{SEARCH_BACKEND_ENV}={raw!r} is not one of {list(_BACKENDS)}; "
               f"using {DEFAULT_SEARCH_BACKEND!r}.")
    return DEFAULT_SEARCH_BACKEND


def _perplexity_max_results(max_results) -> int:
    """`max_results` as an int inside the API's range. Anything that is not a
    positive number falls back to search()'s own default of 3."""
    try:
        value = int(max_results)
    except (TypeError, ValueError):
        return _DEFAULT_MAX_RESULTS
    if value < 1:
        return _DEFAULT_MAX_RESULTS
    return min(value, PERPLEXITY_MAX_RESULTS_CAP)


def _perplexity_domain_filter(domains) -> list:
    """The allow-list for `search_domain_filter`: strings only, trimmed and
    lower-cased, blanks and repeats dropped, at most 20 kept. An entry that
    starts with "-" is dropped: it would turn the request into a deny-list
    (and the API refuses a mix), and every caller means "only these"."""
    out, seen = [], set()
    for domain in domains or []:
        if not isinstance(domain, str):
            continue
        domain = domain.strip().lower()
        if not domain or domain.startswith("-") or domain in seen:
            continue
        seen.add(domain)
        out.append(domain)
        if len(out) == PERPLEXITY_MAX_DOMAINS:
            break
    return out


def _perplexity_wait_s(attempt: int, resp=None) -> float:
    """Seconds to wait after failed attempt number `attempt` (1-based): the
    response's Retry-After when it is a non-negative number (capped), else the
    fixed 1 s / 2 s / 4 s steps."""
    default = _PERPLEXITY_BACKOFF_S[min(attempt, len(_PERPLEXITY_BACKOFF_S)) - 1]
    if resp is None:
        return default
    try:
        wait = float(resp.headers.get("Retry-After"))
    except (AttributeError, TypeError, ValueError):
        return default
    if wait != wait or wait < 0:  # NaN or negative
        return default
    return min(wait, _PERPLEXITY_RETRY_AFTER_CAP_S)


def _perplexity_results(resp, max_results: int) -> list[dict]:
    """Maps a 200 response to [{"url", "snippet", "title"}]. Entries with no
    usable url are skipped; a missing snippet or title becomes ""."""
    try:
        data = resp.json()
    except ValueError:
        print("  [web_search] Perplexity returned 200 with a body that is not JSON.")
        return []
    items = data.get("results") if isinstance(data, dict) else None
    if not isinstance(items, list):
        print("  [web_search] Perplexity returned 200 without a results list.")
        return []
    out = []
    for item in items:
        if not isinstance(item, dict):
            continue
        url = item.get("url")
        if not isinstance(url, str) or not url.strip():
            continue
        snippet, title = item.get("snippet"), item.get("title")
        out.append({
            "url": url,
            "snippet": snippet if isinstance(snippet, str) else "",
            "title": title if isinstance(title, str) else "",
        })
    return out[:max_results]


def _search_perplexity(query: str, domains: list[str] | None, max_results: int,
                       agent_name: str) -> list[dict]:
    key = _model_catalog.perplexity_key()
    if not key:
        _warn_once("perplexity_no_key",
                   f"{SEARCH_BACKEND_ENV}={BACKEND_PERPLEXITY} but "
                   f"{_model_catalog.PERPLEXITY_KEY_ENV} is not set; web search "
                   f"returns no results until it is (there is no fall-back "
                   f"provider in this mode).")
        return []
    if not query:
        return []
    wanted = _perplexity_max_results(max_results)
    payload = {"query": query, "max_results": wanted}
    domain_filter = _perplexity_domain_filter(domains)
    if domain_filter:
        payload["search_domain_filter"] = domain_filter
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}

    for attempt in range(1, _PERPLEXITY_ATTEMPTS + 1):
        is_last = attempt == _PERPLEXITY_ATTEMPTS
        try:
            resp = requests.post(PERPLEXITY_URL, json=payload, headers=headers,
                                 timeout=REQUEST_TIMEOUT)
        except requests.RequestException as exc:
            print(f"  [web_search] Perplexity request failed "
                  f"({type(exc).__name__}), attempt {attempt}/{_PERPLEXITY_ATTEMPTS}.")
            if is_last:
                return []
            time.sleep(_perplexity_wait_s(attempt))
            continue
        except Exception as exc:
            print(f"  [web_search] Perplexity request failed ({type(exc).__name__}) "
                  f"-- not retrying.")
            return []

        status = resp.status_code
        if status == 200:
            log_usage("perplexity", _model_catalog.PERPLEXITY_KEY_ENV, tokens=None,
                      agent_name=agent_name)
            return _perplexity_results(resp, wanted)
        if status == 429 or status >= 500:
            print(f"  [web_search] Perplexity answered {status}, "
                  f"attempt {attempt}/{_PERPLEXITY_ATTEMPTS}.")
            if is_last:
                return []
            time.sleep(_perplexity_wait_s(attempt, resp))
            continue
        # 400 (malformed), 401/402/403 (key dead or out of credit) and any other
        # 4xx: the same request would fail the same way, so nothing to retry.
        message = (f"Perplexity rejected the request ({status}): "
                   f"{resp.text[:300]!r} -- not retrying.")
        print(f"  [web_search] {message}")
        if status in _PERPLEXITY_ERROR_LOG_STATUSES:
            _logger.error("web_search: %s (check %s: dead key or no credit)", message,
                          _model_catalog.PERPLEXITY_KEY_ENV)
        return []
    return []
