"""
eo/quota_sentinel.py: usage read-outs. PV-15 (13b) slimmed this module; it is
never deleted, because the Token Usage tab, `api/task_runner.py` and the Panel
read it.

It reads the usage that `utils/llm_client.log_usage()` already writes on every
call (usage:{provider}:{key_id}:{date}); it keeps no counter of its own.

Public functions:

  * get_usage_history(days)            the Token Usage tab, per provider and per
                                       key (the Perplexity key is included)
  * get_usage_history_scoped(days, ..) the same, per domain or workspace
  * get_ledger_event_counts(session)   read by api/task_runner.py at the end of
                                       every run
  * get_quota_snapshot()               {key: {used, quota, pct, unit,
                                       unit_mismatch, unmetered, cooldown_until,
                                       cooling_down}} for every configured key
                                       plus the Perplexity key

Gone with the free-tier design (PV-15): check_and_alert(),
get_rate_window_snapshot(), the Tavily monthly special case, the Cloudflare
neuron code and the imports of `utils.rate_ledger` and `QUOTA_CONFIG`. Paid
keys have no free-tier quota to alert on; capacity is the key balancer's job
(utils/key_balancer.py) and spend protection is provider-side plus the credit
system.
"""
import os
import sys
from datetime import date, timedelta

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from eo import model_catalog as _model_catalog
from memory.bus import read as bus_read
from memory.bus import read_many as bus_read_many

# Keys that are metered but are not LLM accounts (so AGENT_CAPABILITIES has no
# entry for them): (provider, key variable). Search is billed per request.
_EXTRA_METERED_KEYS = (("perplexity", _model_catalog.PERPLEXITY_KEY_ENV),)


def _key_id_for(agent_key: str, provider: str) -> str:
    """log_usage()'s key_id is the name of the key variable that served the call
    (PV-14 books usage under the leased key's NAME), which is the account's own
    key in AGENT_CAPABILITIES. An entry may carry an explicit "key_id" instead."""
    from eo.registry import AGENT_CAPABILITIES
    info = AGENT_CAPABILITIES.get(agent_key, {})
    return info.get("key_id", agent_key)


def _is_cooling_down(key_env: str) -> bool:
    """True while the key balancer holds `key_env` out of rotation (a 429 block
    or an auth/billing failure). Fails toward "available" on any error."""
    try:
        from utils import key_balancer
        return bool(key_balancer.is_blocked(key_env))
    except Exception:
        return False


def get_quota_snapshot() -> dict:
    """Returns {key: {"used": int, "quota": None, "pct": None, "unit": "requests",
    "unit_mismatch": False, "unmetered": True, "cooldown_until": None,
    "cooling_down": bool}} for every account in AGENT_CAPABILITIES (one per
    configured key) plus one entry for the Perplexity key. The shape (the field
    names) is the one every consumer already reads: the Panel's hiring, the
    executor's retry hiring, generic_worker, GET /api/quota and the frontend.

    PV-15: there is no free-tier ceiling any more, so `quota` and `pct` are None
    (every consumer already treats None as "no verified figure") and `unmetered`
    is True; `used` is today's request count from the per-day usage counter that
    log_usage() writes; `cooling_down` is the key balancer's view
    (utils/key_balancer.is_blocked). `cooldown_until` is always None: the balancer
    does not publish the block's end time.
    """
    from eo.registry import AGENT_CAPABILITIES
    today = date.today().isoformat()
    infos = [
        (agent_key, info.get("provider"), _key_id_for(agent_key, info.get("provider")))
        for agent_key, info in AGENT_CAPABILITIES.items()
    ]
    infos += [(key_env, provider, key_env) for provider, key_env in _EXTRA_METERED_KEYS]

    usage_keys = [f"usage:{provider}:{key_id}:{today}" for _, provider, key_id in infos]
    records = bus_read_many(usage_keys, default={"requests": 0, "tokens": 0})

    snapshot = {}
    for agent_key, provider, key_id in infos:
        record = records[f"usage:{provider}:{key_id}:{today}"]
        snapshot[agent_key] = {
            "used": record.get("requests", 0),
            "quota": None, "pct": None,
            "unit": "requests",
            "unit_mismatch": False,
            "unmetered": True,
            "cooldown_until": None,
            "cooling_down": _is_cooling_down(agent_key),
        }
    return snapshot


def get_usage_history(days: int = 7) -> dict:
    """
    Cross-session, persisted day-by-day usage — the GET /api/usage/history
    candidate flagged in the Part 17 guide. Reads the exact same
    usage:{provider}:{key_id}:{date} keys get_quota_snapshot() reads for
    "today", just repeated across the last `days` calendar dates. No new
    storage, no new write path -- this is a pure read rollup over data
    utils/llm_client.py's log_usage() already writes on every real call.

    Returns:
    {
      "dates": ["2026-07-01", ..., "2026-07-07"],   # oldest -> newest
      "providers": {
        "groq": {"tokens": [d0, d1, ...], "requests": [d0, d1, ...],
                  "total_tokens": int, "avg_tokens_per_day": float},
        ...
      },
      "accounts": {
        "EO_INSPECTOR_GROQ_KEY_1": {"provider": "groq",
                                     "tokens": [d0, d1, ...]},
        ...
      }
    }

    Provider-level series SUM every account under that provider for each
    day -- mirrors how get_quota_snapshot()'s pct is already a
    per-account number, but a dashboard comparing "Groq vs Cerebras vs
    Mistral" wants one line per provider, not one per account. The
    per-account breakdown is kept too (under "accounts"), for a drill-
    down view or per-key debugging, without a second round of reads.
    """
    from eo.registry import AGENT_CAPABILITIES

    dates = [(date.today() - timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)]

    agent_infos = []
    for agent_key, info in AGENT_CAPABILITIES.items():
        provider = info.get("provider")
        key_id = _key_id_for(agent_key, provider)
        agent_infos.append((agent_key, provider, key_id))
    # PV-15: search is metered too. `utils/web_search.py` logs every Perplexity
    # call under usage:perplexity:PERPLEXITY_API_KEY:{date}; without this row the
    # Token Usage tab would lose search usage (Tavily had its own special case).
    for provider, key_env in _EXTRA_METERED_KEYS:
        agent_infos.append((key_env, provider, key_env))

    # Fix — this used to be a nested loop calling bus_read() once per
    # (account, date) pair, sequentially: accounts * days blocking round
    # trips in a row, each one a full HTTPS request (bus.py talks to
    # Upstash Redis over REST). That's what was turning a handful of
    # accounts x 7 days into dozens of sequential network calls and the
    # 30s+ wait on this endpoint. Every (account, date) key is
    # independent, so fetch them all in ONE round trip via MGET instead.
    all_keys = [
        f"usage:{provider}:{key_id}:{d}"
        for agent_key, provider, key_id in agent_infos
        for d in dates
    ]
    records = bus_read_many(all_keys, default={"requests": 0, "tokens": 0})

    results_by_agent = {agent_key: {} for agent_key, _, _ in agent_infos}
    for agent_key, provider, key_id in agent_infos:
        for d in dates:
            record = records[f"usage:{provider}:{key_id}:{d}"]
            results_by_agent[agent_key][d] = (record.get("tokens", 0), record.get("requests", 0))

    providers = {}
    accounts = {}

    for agent_key, provider, key_id in agent_infos:
        tokens_series = [results_by_agent[agent_key][d][0] for d in dates]
        requests_series = [results_by_agent[agent_key][d][1] for d in dates]

        accounts[agent_key] = {"provider": provider, "tokens": tokens_series, "requests": requests_series}

        if provider not in providers:
            providers[provider] = {"tokens": [0] * days, "requests": [0] * days}
        providers[provider]["tokens"] = [
            a + b for a, b in zip(providers[provider]["tokens"], tokens_series)
        ]
        providers[provider]["requests"] = [
            a + b for a, b in zip(providers[provider]["requests"], requests_series)
        ]

    for provider, series in providers.items():
        total = sum(series["tokens"])
        series["total_tokens"] = total
        series["avg_tokens_per_day"] = round(total / days, 1) if days else 0.0

    return {"dates": dates, "providers": providers, "accounts": accounts}


def get_usage_history_scoped(days: int = 7, domain: str = None, workspace_id: str = None) -> dict:
    """New in Part 2 §2.6 -- the "per project or per section" breakdown
    the blueprint asked for and the original TokenUsageTab.jsx view (per
    provider / per account, above) didn't cover. Reads the
    usage_by_domain:{domain}:{date} / usage_by_workspace:{workspace_id}:{date}
    keys utils/llm_client.py's log_usage() now writes (Part 2 §2.6)
    alongside its existing per-account key -- same MGET-in-one-round-trip
    approach as get_usage_history() above, same reasoning: don't turn a
    handful of dates into that many sequential network calls.

    Deliberately a SEPARATE function rather than new params bolted onto
    get_usage_history() above: that function's {dates, providers,
    accounts} return shape is a real, depended-on contract (the
    UsageHistoryPanel component already reads it), and a domain/workspace
    query has no "providers"/"accounts" breakdown to offer -- the
    secondary keys are pure aggregates, not tagged by provider/account.
    Changing that function's shape conditionally would make it harder to
    reason about for every existing caller; a new function with its own
    shape is the honest choice.

    domain and workspace_id, if both given, are read as two INDEPENDENT
    series, not intersected -- log_usage() doesn't write a joint
    domain+workspace key (e.g. "coding tasks in workspace X" specifically),
    since there's no caller asking for that specific cut yet; add a joint
    key later if one shows up. Passing neither returns both series as
    None rather than raising, so a caller can be lazy about the condition.

    Returns:
    {
      "dates": ["2026-07-01", ..., "2026-07-07"],
      "domain": {"tokens": [...], "requests": [...],
                 "total_tokens": int, "avg_tokens_per_day": float} | None,
      "workspace": {"tokens": [...], "requests": [...],
                    "total_tokens": int, "avg_tokens_per_day": float} | None,
    }
    """
    dates = [(date.today() - timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)]

    def _series_for(prefix: str, scope_id: str):
        if not scope_id:
            return None
        keys = [f"{prefix}:{scope_id}:{d}" for d in dates]
        records = bus_read_many(keys, default={"requests": 0, "tokens": 0})
        tokens_series = [records[f"{prefix}:{scope_id}:{d}"].get("tokens", 0) for d in dates]
        requests_series = [records[f"{prefix}:{scope_id}:{d}"].get("requests", 0) for d in dates]
        total = sum(tokens_series)
        return {
            "tokens": tokens_series,
            "requests": requests_series,
            "total_tokens": total,
            "avg_tokens_per_day": round(total / days, 1) if days else 0.0,
        }

    return {
        "dates": dates,
        "domain": _series_for("usage_by_domain", domain),
        "workspace": _series_for("usage_by_workspace", workspace_id),
    }


def get_ledger_event_counts(session_id: str) -> dict:
    """Phase 8c -- reads back the ledger_events:{session_id} counter
    utils/llm_client.py's _record_ledger_event() writes during the run,
    for api/task_runner.py's end-of-run_task() per-task summary. Pure
    read, no side effect (mirrors get_quota_snapshot()/
    get_rate_window_snapshot()'s own "no alerting/mutation on a plain
    read" posture).

    Returns {"wait": int, "reroute": int, "provider_failure": int} --
    "wait"/"reroute" are ledger-caused gating decisions (no call went
    out, or a call went out and hit a rate-limit response that the
    ledger then routed around); "provider_failure" is a call that
    actually went out and came back with a transient provider error.
    Keeping them apart is the whole point of this counter: a run that's
    slow because the ledger is being cautious is a very different
    signal from a run that's slow because providers are actually
    erroring.

    Zero counts (rather than missing) for a session_id with no calls
    yet, or where session_id is falsy -- same "empty dict/default
    rather than raising" posture bus_read's own default= param already
    gives every other reader in this module."""
    if not session_id:
        return {"wait": 0, "reroute": 0, "provider_failure": 0}
    return bus_read(f"ledger_events:{session_id}",
                     default={"wait": 0, "reroute": 0, "provider_failure": 0})
