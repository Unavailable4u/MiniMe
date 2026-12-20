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

PV-15: the quota-ranking helpers this module used to carry (_rank_accounts,
_candidate_pool, _ensure_cross_org_redundancy, _dynamic_max_chain_steps,
_rank_by_live_headroom, _headroom_score, _org_for, _cloudflare_token_env_for)
and the MAX_CHAIN_STEPS constants are deleted. Grep showed no caller outside
their own tests, which were deleted with them. This module no longer imports
eo.registry, so the old circular-import warning about it no longer applies;
callers may still import it lazily.
"""
import logging
import os
import re
import sys

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from eo import model_catalog as _catalog  # PV-10; pure module, no import cycle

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
# that module is retired; nothing in this module reads that one.
def _provider_default_models() -> dict:
    defaults = {}
    for spec in _catalog.MODELS.values():
        defaults.setdefault(spec["provider"], spec["id"])
    return defaults


PROVIDER_DEFAULT_MODEL = _provider_default_models()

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
