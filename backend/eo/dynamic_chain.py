"""
eo/dynamic_chain.py — the shared fallback-chain builders (build_fallback_chain,
build_fallback_chain_excluding, chain_step_for) that ~32 agent modules call.

PV-10 of the provider consolidation (provider_consolidation_guide, PV-10): the
three public builders keep their names and signatures but now sit on the model
catalog (eo/model_catalog.py) instead of ranking ~50 free-tier accounts:

  * build_fallback_chain(role, ...) is the role's slot chain: the slot's
    preferred models, then every other catalog model (the tail rule, PD-11).
    No role depends on one model and no step is pinned to a key.
  * A step is {"provider", "model", "pool", "key_env", "effort_class"}. `key_env`
    is only a HINT; from PV-14 the key balancer picks the key at call time.
  * build_fallback_chain_excluding(role, exclude_keys) clears the hint of every
    step whose hint is excluded; it never removes a step and is never empty.
  * chain_step_for(agent_key) accepts any key name, old or new, and returns the
    default step of that key's pool.
  * `quota_status` is accepted and ignored (nothing is ranked by quota any more).

The quota-ranking helpers below (_rank_accounts, _candidate_pool,
_ensure_cross_org_redundancy, _dynamic_max_chain_steps, _rank_by_live_headroom,
_headroom_score, _org_for, _cloudflare_token_env_for) are no longer called by the
builders. They stay in place, unused, until PV-15 deletes them once grep proves
they have no callers. Everything from here to the end of this docstring is the
history of the old design.

Original description:

eo/dynamic_chain.py — shared quota-aware, cooldown-aware, multi-provider
fallback-chain builder for REAL-ACTION agents.

Background: agents/generic_worker.py already solved this problem for
every role it routes (Fix A / Fix 4a in that file: _build_fallback_chain()
/ _chain_step_for() / _dynamic_max_chain_steps()) -- it ranks candidate
accounts by live quota, skips anything currently cooling down
(eo/panel.py's _is_cooling_down()), and spreads the chain across
DIFFERENT providers so one provider-wide outage/rate-limit event can't
take out the whole chain.

But three REAL_ACTION_ROLES modules never got this: agents/
hardware_speccer.py, agents/architecture_diagrammer.py, and agents/
part_price_finder.py each call utils.llm_client.generate_text() with
their own hardcoded, length-1 (or length-2) module-level CHAIN pointing
at one specific key_env. None of them are tagged in eo/registry.py's
AGENT_CAPABILITIES either, so even if they wanted to use
_best_match()/_build_fallback_chain(), there was nothing for those
functions to select from. Root-caused 2026-08-12: a single exhausted
GROQ_API_KEY took down hardware_speccer's price lookups AND
architecture_diagrammer's own generation in the same run, back to back,
because both were quietly sharing that one unmonitored, un-fallback-able
key.

This module is that same logic, extracted so any real-action agent can
reuse it without duplicating (or drifting out of sync with)
generic_worker.py's copy. generic_worker.py itself is left untouched --
it already works -- this is additive.

IMPORTANT -- import this LAZILY (inside a function, not at module level)
from any agents/*.py file that eo/registry.py imports at load time. This
module imports eo.registry.AGENT_CAPABILITIES at ITS OWN module level, so
a module-level import from an eagerly-imported agent module would close
the exact circular loop agents/generic_worker.py's own docstring already
flags and avoids the same way:
    eo.registry -> agents.<some_agent> -> eo.dynamic_chain -> eo.registry
By the time an agent's run_*() function is actually CALLED (not just
imported), eo.registry has always finished loading, so a deferred,
inside-the-function import is safe.
"""
import logging
import os
import re
import sys

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from eo import model_catalog as _catalog  # PV-10; pure module, no import cycle
from eo.registry import AGENT_CAPABILITIES

# Phase 5, Patch C: loud, non-fatal "we have no redundancy for this role
# right now" signal -- same posture as eo/executor.py's _trace_logger
# (a warning, never a raise; chain building must never fail just because
# logging did). Feeds Phase 8's observability work later; for now this is
# the whole signal.
_logger = logging.getLogger("eo.dynamic_chain")

# PV-10: the default model of each chat provider, READ FROM THE CATALOG (the
# first catalog model of that provider): groq -> openai/gpt-oss-120b,
# gemini -> gemini-3.1-flash-lite, anthropic -> claude-haiku-5-5. The old
# hand-kept table (cerebras, openrouter/free, mistral-large-latest, the HF and
# Cloudflare models, ...) named providers and aliases that no longer exist.
# agents/generic_worker.py keeps its own copy for eo/quota_sentinel.py until
# PV-15; nothing in this module reads that one.
def _provider_default_models() -> dict:
    defaults = {}
    for spec in _catalog.MODELS.values():
        defaults.setdefault(spec["provider"], spec["id"])
    return defaults


PROVIDER_DEFAULT_MODEL = _provider_default_models()

# Same reasoning as generic_worker.py's own constants: 3 accounts deep is
# enough to survive one exhausted account plus one full provider-wide
# outage; the dynamic ceiling avoids turning a large multi-provider
# roster into a dozen sequential HTTP round-trips before giving up.
MAX_CHAIN_STEPS = 3
MAX_CHAIN_STEPS_CEILING = 6


def _headroom_score(key: str) -> float:
    """Phase 5, Patch A — pure read helper, no behavior change yet:
    _rank_accounts() doesn't consult this until Patch B wires it in.

    Returns 0.0 (fully open) .. 1.0 (no headroom left) for how close
    THIS account is, right now, to whichever ceiling
    rate_ledger.can_proceed()/reserve() would actually gate it against
    for its default model (PROVIDER_DEFAULT_MODEL above) — the "live
    headroom" signal Phase 5's plan calls for, as opposed to the
    static/daily quota_status figure eo/panel.py's _best_match() and
    _usage_fraction() already rank by.

    Derives (provider, key_id, model) the same way chain_step_for() and
    eo/concurrency_gate.py's _candidate_identity() both already do:
    key_id is the AGENT_CAPABILITIES key itself (key_env) for every
    provider except cloudflare, where it's that account's own
    account_id_env (info["key_id"], falling back to the key itself if
    somehow absent).

    Precedence mirrors rate_ledger.can_proceed()'s own rule ordering
    (provider-reported over the self-tracked window): an exact
    remaining_tokens/remaining_requests == 0 from a live provider
    response is the strongest possible "no headroom" signal available,
    so that short-circuits straight to 1.0 before falling back to the
    sliding window's own pct_used, then ("requests" gating mode only)
    the daily pct_used. Any provider/model with no verified
    QUOTA_CONFIG limit to compute a pct against, or with no usage
    recorded for it yet at all, reads as 0.0 -- fully open -- matching
    rate_ledger.py's own fail-open posture everywhere else in that
    module's family, and keeping an unconfigured/never-used account
    from being unfairly penalized just for having no history.
    """
    from utils import rate_ledger  # deferred — see module docstring

    info = AGENT_CAPABILITIES.get(key)
    if info is None:
        return 0.0
    provider = info.get("provider")
    if provider is None:
        return 0.0
    model = PROVIDER_DEFAULT_MODEL.get(provider, "")
    key_id = info.get("key_id", key) if provider == "cloudflare" else key

    snapshot = rate_ledger.headroom_snapshot(provider, key_id, model)

    reported = snapshot.get("provider_reported")
    if reported is not None:
        remaining = (reported.get("remaining_requests")
                     if snapshot.get("gating_mode") == "requests"
                     else reported.get("remaining_tokens"))
        if remaining is not None and remaining <= 0:
            return 1.0

    window_pct = (snapshot.get("sliding_window") or {}).get("pct_used")
    if window_pct is not None:
        return max(0.0, min(1.0, window_pct))

    daily = snapshot.get("daily")
    if daily is not None and daily.get("pct_used") is not None:
        return max(0.0, min(1.0, daily["pct_used"]))

    return 0.0


def _cloudflare_token_env_for(account_id_env: str) -> str:
    """Same derivation as agents/generic_worker.py's own
    _cloudflare_token_env_for() -- mirrored, not imported, for the same
    lazy-import-safety reason as PROVIDER_DEFAULT_MODEL above."""
    if account_id_env.startswith("CLOUDFLARE_ACCOUNT_ID_"):
        n = account_id_env.rsplit("_", 1)[-1]
        return f"CLOUDFLARE_API_KEY_{n}"
    if account_id_env.startswith("CF_SCANNER_RESERVE_") and account_id_env.endswith("_ACCOUNT_ID"):
        n = account_id_env[len("CF_SCANNER_RESERVE_"):-len("_ACCOUNT_ID")]
        return f"CF_SCANNER_RESERVE_{n}_API_TOKEN"
    raise ValueError(f"Don't know how to derive a token_env for account_id_env {account_id_env!r} "
                     f"— add its naming pattern to _cloudflare_token_env_for().")


def _pool_of_key(key_env: str):
    """The catalog pool a (new-style) key variable name belongs to, or None.
    `DEV_GROQ_API_KEY` serves both Groq pools; the first one (groq-120b) wins."""
    for pool, spec in _catalog.POOLS.items():
        if key_env == spec["dev_key_env"] or re.fullmatch(re.escape(spec["key_prefix"]) + r"[0-9]+", key_env):
            return pool
    return None


def chain_step_for(agent_key: str) -> dict:
    """Any key variable name (old or new) -> the default step of that key's pool:

        {"provider", "model", "pool", "key_env", "effort_class"}

    `key_env` is the (resolved) key name, a HINT, never a pin (PD-11). The model
    is the one the pool serves. PV-10 behaviour:

      * a new name (`PROD_GROQ_120B_KEY_2`, a `DEV_*` key) keeps its own number;
      * an old Groq, Gemini or Anthropic name maps to the primary key of the
        matching pool (`GROQ_API_KEY_9` -> a groq-120b step);
      * a name of a RETIRED provider (Cloudflare, Mistral, OpenRouter,
        HuggingFace) returns the default slot's primary step and logs a warning
        (eo.model_catalog.resolve_legacy_key_env), so a resumed run or an old
        Panel plan never fails on it;
      * an unknown name (a typo, a non-string, `PERPLEXITY_API_KEY`, which is a
        search key) raises KeyError, as the old table lookup did.
    """
    resolved = _catalog.resolve_legacy_key_env(agent_key)  # KeyError for an unknown name
    pool = _pool_of_key(resolved)
    if pool is None:
        raise KeyError(agent_key)
    model = next(spec for spec in _catalog.MODELS.values() if spec["pool"] == pool)
    return {
        "provider": model["provider"],
        "model": model["id"],
        "pool": pool,
        "key_env": resolved,
        "effort_class": _catalog.effort_class(_catalog.DEFAULT_SLOT),
    }


def build_fallback_chain_preferring(role: str, key_env, move_first: bool = True) -> list:
    """build_fallback_chain(role) for one worker of a parallel pool that was
    handed a key name (PV-11b).

    The key is a PREFERENCE (PD-11). Its name, old or new, is resolved to a
    catalog key. When that key's pool serves one of the role's slot models, the
    model's step goes first and carries the key, so sibling workers spread over
    the slot's providers. When it serves a model of the tail only, the step stays
    where it is and carries the key: a worker's rotation never moves a role onto
    a model its slot does not list. No step is added or removed. A missing or
    unknown name leaves the role's chain as it is.

    move_first=False (PV-11c) only sets the key on its step and keeps the slot's
    order. The code pools use it for keys their own rotation picked, so every
    worker starts on the slot's first model; a caller's key_override moves it.
    """
    chain = build_fallback_chain(role)
    if not key_env or not isinstance(key_env, str):
        return chain
    return _prefer_key(chain, _catalog.slot_for_role(role), role, key_env, move_first)


def _prefer_key(chain: list, slot: str, role: str, key_env: str, move_first: bool) -> list:
    """The key-preference rule of build_fallback_chain_preferring (see its
    docstring), on a chain already built from `slot`. Shared with
    build_voter_chain so both apply exactly the same rule."""
    try:
        name = _catalog.resolve_legacy_key_env(key_env, slot=slot)
    except KeyError:
        _logger.warning("%s: %r is not a known key name; ignoring it", role, key_env)
        return chain
    pool = _pool_of_key(name)
    for index, step in enumerate(chain):
        if step["pool"] == pool:
            step["key_env"] = name
            if move_first and index < len(_catalog.SLOTS[slot]):
                chain.insert(0, chain.pop(index))
            break
    return chain


VOTE_SLOT_LETTERS = "abc"


def vote_slot(voter_index: int) -> str:
    """The catalog slot of voter `voter_index` (counting from 0): `vote-a`,
    `vote-b`, `vote-c`, then `vote-a` again. The three slots start on three
    different model families (gpt-oss-120b, Haiku, Gemini), so a committee of
    two or more voters is never one model (PV-12)."""
    return "vote-" + VOTE_SLOT_LETTERS[int(voter_index) % len(VOTE_SLOT_LETTERS)]


def build_voter_chain(role: str, voter_index: int, key_env=None, move_first: bool = False) -> list:
    """The chain of one voter of a committee (PV-12):
    slot_chain(vote_slot(voter_index), role). It starts on the voter's own
    model family and still ends with every other catalog model (the tail
    rule), so a busy or failing first model is replaced, never skipped.

    `role` only labels the effort class (ROLE_EFFORT_CLASS override, else the
    heavy class of the vote slots); it does not choose the slot.

    key_env: a worker's key is a PREFERENCE, exactly as in
    build_fallback_chain_preferring: its model's step carries it. With
    move_first=True (a caller's key_override) that model also goes first when
    the voter's slot lists it, which gives up the family rotation on purpose:
    the Panel chose that account. A missing or unknown name leaves the chain
    as it is.
    """
    slot = vote_slot(voter_index)
    chain = _catalog.slot_chain(slot, role)
    if not key_env or not isinstance(key_env, str):
        return chain
    return _prefer_key(chain, slot, role, key_env, move_first)


def _dynamic_max_chain_steps(quota_status: dict) -> int:
    from eo.panel import _is_cooling_down  # deferred — see module docstring

    live_providers = {
        info.get("provider")
        for key, info in AGENT_CAPABILITIES.items()
        if not _is_cooling_down(key, quota_status)
    }
    return max(MAX_CHAIN_STEPS, min(MAX_CHAIN_STEPS_CEILING, len(live_providers)))


def _rank_by_live_headroom(candidates: list, quota_status: dict) -> list:
    """Phase 5, Patch B — the new ranking rule: live headroom (Patch A's
    _headroom_score(), ascending -- least-full account first) as the
    primary signal, daily quota fraction (eo/panel.py's own
    _usage_fraction(), ascending) as the tiebreaker for whenever live
    data is equal or absent, e.g. a fresh account with nothing recorded
    yet reads 0.0 on both and falls back to daily-quota ordering same
    as before this patch."""
    from eo.panel import _usage_fraction  # deferred — see module docstring

    return sorted(
        candidates,
        key=lambda k: (_headroom_score(k), _usage_fraction(k, quota_status)),
    )


def _candidate_pool(role: str, quota_status: dict, exclude: set) -> list:
    """Phase 5, Patch B — replaces the old per-step delegation to
    eo/panel.py's _best_match(). _best_match() only ever ranks by daily
    quota_status (see its own docstring), so it has no way to prefer an
    account with real headroom *this minute* over one that merely looks
    good on a whole-day aggregate. This builds the same natural-role-
    tagged-first-then-full-pool candidate set _best_match() would, with
    the same cooldown/exclude filtering, but leaves the ranking itself
    to _rank_by_live_headroom() above instead of _best_match()'s own
    80%-cutoff logic -- Patch B's ordering already IS the selection
    rule, so there's no separate cutoff check layered on top here.

    Returns the full ranked candidate list (best first), not just the
    winner -- Patch C needs to see the rest of the pool to find a
    second-org candidate the provider-spread loop didn't reach."""
    from eo.panel import _is_cooling_down  # deferred — see module docstring

    natural_candidates = [
        key for key, info in AGENT_CAPABILITIES.items()
        if role in info.get("natural_roles", []) and key not in exclude
        and not _is_cooling_down(key, quota_status)
    ]
    if natural_candidates:
        return _rank_by_live_headroom(natural_candidates, quota_status)

    # No natural-role match at all (as opposed to _best_match()'s other
    # fall-through case -- every natural match over-cutoff -- which no
    # longer exists now that there's no cutoff check): fall back to the
    # full account pool, same three-tier "nothing left" ladder
    # _best_match() itself uses, so a caller mid-migration off that
    # function sees identical degenerate-case behavior.
    all_candidates = [
        k for k in AGENT_CAPABILITIES.keys()
        if k not in exclude and not _is_cooling_down(k, quota_status)
    ]
    if not all_candidates:
        all_candidates = [k for k in AGENT_CAPABILITIES.keys() if not _is_cooling_down(k, quota_status)]
    if not all_candidates:
        all_candidates = list(AGENT_CAPABILITIES.keys())

    return _rank_by_live_headroom(all_candidates, quota_status)


def _rank_accounts(role: str, quota_status: dict, exclude: set, max_steps: int) -> list:
    """Shared core of build_fallback_chain()/build_fallback_chain_excluding()
    below: same provider-spreading algorithm as agents/generic_worker.py's
    _build_fallback_chain(), generalized over a caller-supplied starting
    `exclude` set so a parallel worker pool can hand each of its own
    threads a chain that also skips whichever accounts its SIBLING
    threads already claimed (see build_fallback_chain_excluding()).

    Phase 5, Patch B: the per-step candidate pick now comes from
    _candidate_pool()/_rank_by_live_headroom() (live headroom first,
    daily quota as tiebreaker) instead of delegating to eo/panel.py's
    _best_match(). The provider-spreading loop structure itself --
    prefer a fresh provider this round, fall back to a repeat provider
    only if nothing fresh is left, stop when the whole pool is
    exhausted -- is unchanged."""
    chain_keys = []
    used_providers = {
        AGENT_CAPABILITIES[k].get("provider") for k in exclude if k in AGENT_CAPABILITIES
    }
    exclude = set(exclude)

    for _ in range(max_steps):
        provider_exclude = exclude | {
            key for key, info in AGENT_CAPABILITIES.items()
            if info.get("provider") in used_providers
        }
        pool = _candidate_pool(role, quota_status, exclude=provider_exclude)
        if not pool:
            # No fresh-provider candidate left this round -- allow a
            # repeat provider rather than leaving this chain slot empty.
            pool = _candidate_pool(role, quota_status, exclude=exclude)
        if not pool:
            break  # genuinely nothing left in the whole account pool
        candidate = pool[0]
        chain_keys.append(candidate)
        exclude.add(candidate)
        used_providers.add(AGENT_CAPABILITIES[candidate].get("provider"))

    return chain_keys


def _org_for(provider: str, key: str) -> str:
    """Phase 5, Patch C — the identity used to count "genuinely distinct
    organizations" for the cross-org redundancy guarantee below.

    Default: the AGENT_CAPABILITIES key itself. Every multi-key
    provider in this pool other than OpenRouter follows the same
    "N separate accounts, N separate keys" convention OR-0 (Phase 3g)
    confirmed specifically for Cerebras ("9 separate keys, from what
    the code's comments describe as genuinely separate accounts") --
    so, absent evidence otherwise, each key here defaults to counting
    as its own org. This deliberately does NOT collapse same-provider
    keys together: the provider-spread loop in _rank_accounts() above
    already tracks provider-level diversity for its own (outage-
    avoidance) purposes, and org-scoped-cap redundancy is a related
    but separate property from provider diversity.

    OpenRouter is the one deliberate exception, and this is the whole
    reason this helper exists rather than just using the key directly:
    OR-0 (Phase 3g) has NOT yet confirmed whether OpenRouter's
    50-1000/day, 20/min free-tier limits are scoped per API key or per
    account -- ASSUMPTION FLAGGED, ungrounded either way until OR-0's
    10-minute verification check (generate 2 keys under one account,
    exhaust one, see if the other is independently usable) actually
    runs. Until then, every OPENROUTER_* key collapses to the SAME org
    identity here -- the conservative default, since crediting N
    independent orgs for N keys that might actually share one
    account-level quota would silently reproduce the exact
    single-shared-key bug this codebase already paid to fix once (see
    output_organizer.py's and report_writer.py's comments on that
    prior Cerebras incident). Revisit this the moment OR-0 lands with
    a real answer -- see OR-5's note in the plan for the update this
    function will need either way (either it stays exactly as-is,
    confirmed-conservative-and-correct, or every OPENROUTER_* key gets
    its own real per-account org id once that's known)."""
    if provider == "openrouter":
        return "openrouter"
    return key


def _ensure_cross_org_redundancy(role: str, chain_keys: list, quota_status: dict,
                                  start_exclude: set) -> list:
    """Phase 5, Patch C — post-pass on a chain _rank_accounts() already
    built: guarantee at least 2 chain entries from genuinely distinct
    orgs (per _org_for() above) whenever the pool actually allows it.

    Multiple keys within the SAME org don't provide real redundancy
    against an org-scoped cap (this module's own docstring traces the
    2026-08-12 incident this whole file exists to prevent a repeat of)
    -- so a chain that only ever reached one distinct org, even if it
    already has 2+ entries (e.g. two OPENROUTER_* keys, which _org_for()
    treats as the same org), is not actually redundant yet.

    An empty chain_keys (build_fallback_chain() found NOTHING at all
    for this role) is left untouched -- that's a total build failure,
    not a redundancy gap, and belongs to whatever the caller's own
    empty-chain handling already does, not this function's log line.

    If the pool has a second-org candidate the provider-spread loop
    in _rank_accounts() didn't reach (e.g. it stopped after max_steps,
    or every fresh-provider candidate that round happened to be
    excluded), force-append it -- deliberately allowed to push the
    chain one entry past max_steps, since real redundancy here matters
    more than the round-count heuristic. If genuinely no second-org
    candidate exists anywhere in the pool, emit a loud
    chain_redundancy_gap warning instead of silently returning a
    chain with no real redundancy -- a real signal worth surfacing at
    chain-build time (feeds Phase 8) rather than discovering it only
    when the sole org's accounts all fail together."""
    if not chain_keys:
        return chain_keys

    orgs_in_chain = {
        _org_for(AGENT_CAPABILITIES[k].get("provider"), k) for k in chain_keys
    }
    if len(orgs_in_chain) >= 2:
        return chain_keys

    exclude = set(start_exclude) | set(chain_keys)
    # Whole-pool search, not provider-restricted -- _rank_accounts()'s
    # provider-spread loop already had its shot at spreading and came
    # up short (that's how we got here); this is the belt-and-suspenders
    # pass, not a repeat of the same search with the same blind spots.
    #
    # _candidate_pool()'s own last-resort fallback tier (mirroring
    # _best_match()'s degenerate case) deliberately IGNORES `exclude`
    # as a last resort, on the theory that a repeat account beats no
    # account at all for _rank_accounts()'s own retry loop. That's the
    # wrong instinct here -- an account this function was explicitly
    # told to skip (already in the chain, or a sibling worker's claimed
    # account) must never come back via this search -- so the exclude
    # filter is re-applied explicitly rather than trusted to the pool.
    pool = [k for k in _candidate_pool(role, quota_status, exclude=exclude) if k not in exclude]
    second_org_candidate = next(
        (k for k in pool
         if _org_for(AGENT_CAPABILITIES[k].get("provider"), k) not in orgs_in_chain),
        None,
    )
    if second_org_candidate is not None:
        return chain_keys + [second_org_candidate]

    _logger.warning(
        "chain_redundancy_gap: role=%r has no second-org candidate available "
        "right now -- chain=%r is running with only ONE distinct org's worth "
        "of redundancy (orgs=%r). Every account belonging to any other org "
        "is either excluded, cooling down, or not provisioned for this role.",
        role, chain_keys, sorted(orgs_in_chain),
    )
    return chain_keys


def build_fallback_chain(role: str, quota_status: dict = None, max_steps: int = None) -> list:
    """Returns a ready-to-use generate_text() chain (a list of step dicts) for
    `role`: the preferred models of the role's slot, then every other catalog
    model (the tail rule, PD-11), so no role ever depends on one model.

    PV-10: this used to rank ~50 free-tier accounts by quota and live headroom.
    It is now `slot_chain(slot_for_role(role), role)[:max_steps]`:

      * each step is {"provider", "model", "pool", "key_env", "effort_class"};
        `key_env` is a HINT (the pool's primary key), never a pin: from PV-14
        the key balancer picks the key at call time;
      * `effort_class` is ROLE_EFFORT_CLASS[role] if the role has an override,
        otherwise the class of its slot (fast -> light, work and long ->
        standard, code and vote-* -> heavy);
      * an unknown role runs on the `work` slot with one warning; it never
        raises.

    role: the role name (e.g. "hardware_speccer", "architecture_diagrammer").
    quota_status: accepted for compatibility and ignored; nothing is ranked by
        quota any more.
    max_steps: None returns the whole chain (the slot's own models and the
        tail). An integer keeps only that many leading steps.
    """
    chain = _catalog.slot_chain(_catalog.slot_for_role(role), role)
    if max_steps is not None:
        chain = chain[:max(0, max_steps)]
    return chain


def _resolved_exclusions(exclude_keys, slot: str) -> set:
    """`exclude_keys` (a set, list or None; a lone string counts as one name)
    as a set of current key names: old names are resolved to the pool key they
    now mean, names that cannot be resolved are kept as given, and anything that
    is not a string is ignored. Never raises."""
    if not exclude_keys:
        return set()
    if isinstance(exclude_keys, str):
        exclude_keys = [exclude_keys]
    resolved = set()
    for name in exclude_keys:
        if not isinstance(name, str):
            continue
        try:
            resolved.add(_catalog.resolve_legacy_key_env(name, slot=slot))
        except KeyError:
            resolved.add(name)
    return resolved


def build_fallback_chain_excluding(role: str, exclude_keys, quota_status: dict = None) -> list:
    """Same chain as build_fallback_chain(role), for parallel worker pools (see
    agents/hardware_speccer.py's _populate_prices() and eo/executor.py's
    concurrent groups) that already handed distinct keys to sibling workers.

    PV-10: legacy names in `exclude_keys` are resolved to their current pool
    key; every step whose key hint is excluded has the hint CLEARED (its
    `key_env` is dropped), so the balancer picks another key of that pool at call
    time (PV-14; until then eo.model_catalog.step_key_hint gives the pool's
    primary key). It NEVER removes a step and NEVER returns an empty chain: with
    only a few accounts, excluding the siblings' keys would otherwise exclude
    everything, and _populate_prices() relies on getting a usable chain back.
    `quota_status` is accepted and ignored.
    """
    slot = _catalog.slot_for_role(role)
    excluded = _resolved_exclusions(exclude_keys, slot)
    chain = _catalog.slot_chain(slot, role)
    for step in chain:
        if step.get("key_env") in excluded:
            del step["key_env"]
    return chain
