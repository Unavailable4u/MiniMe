"""
eo/worker_pool.py — shared worker selection for any parallel-fan-out pool
(Part 6 §6.2).

Extracted from agents/code_writers.py's _eligible_pool()/_select_workers(),
which were already generic over anything with a ROLE_TAG in
AGENT_CAPABILITIES's natural_roles — the only thing hardcoded to coding
was the constant ROLE_TAG = "implementer" itself. Both functions now take
role_tag as a parameter instead.

Any future parallel pool (agents/content_adapter_pool.py being the first,
Part 6 §6.2) gets the exact same selection for free by calling these with
its own role_tag, instead of a copy-pasted second implementation that could
drift out of sync with this one.

PV-09 (provider consolidation): AGENT_CAPABILITIES is now a view of the
model catalog (one entry per configured key, every entry able to serve every
role), so the old quota-ranked "least-used accounts first, at most one worker
per account" rotation is gone. With a handful of accounts it silently cut the
parallel workers of Expert and Beast modes. Selection now returns EXACTLY
`worker_count` entries, cycling through the configured keys, the keys of the
role's preferred pool first. The keys it returns are HINTS (PD-11): the
balancer decides at call time, so a repeated key is fine.
"""

import importlib
import os
import sys

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from eo import model_catalog
from relay.emitter import emit_event  # NEW — CO4 patch 3

AGENT_CAPABILITIES = None


def _eligible_pool(role_tag: str) -> list:
    """Every account tagged for this role — base AND reserve accounts
    alike. Mode plays no part in who's ELIGIBLE; only in how many of
    them get used at once (see _select_workers(), below)."""
    capabilities = AGENT_CAPABILITIES
    if capabilities is None:
        # Import dynamically on purpose to avoid the registry -> agents -> worker_pool cycle; tests monkeypatch AGENT_CAPABILITIES.
        capabilities = importlib.import_module("eo.registry").AGENT_CAPABILITIES

    return [key for key, info in capabilities.items() if role_tag in info.get("natural_roles", [])]


def _preferred_pool_names(role_tag: str) -> list:
    """Catalog pool names in the order the role tag's slot prefers them. A tag
    with no slot (ROLE_TO_SLOT is filled by PV-11) uses the default slot. No
    warning: a role TAG here is not an unknown role, just one that has not been
    mapped yet."""
    slot = model_catalog.ROLE_TO_SLOT.get(role_tag)
    if slot not in model_catalog.SLOTS:
        slot = model_catalog.DEFAULT_SLOT
    return model_catalog.pool_order(slot)


def _order_by_preferred_pool(role_tag: str, keys: list) -> list:
    """`keys` with those of the role's preferred pool first, then the next
    pool's, and so on. Keys that belong to no catalog pool (a test's fake
    account, say) come last. The order inside a pool, and among unknown keys,
    is the order of `keys` (the registry's)."""
    rank = {}
    for position, pool in enumerate(_preferred_pool_names(role_tag)):
        for name in model_catalog.pool_key_names(pool):
            rank.setdefault(name, position)
    unknown = len(rank) + len(model_catalog.POOLS)
    return sorted(keys, key=lambda name: rank.get(name, unknown))


def _select_workers(role_tag: str, worker_count: int, key_override=None,
                     session_id: str = None, agent_name: str = None) -> list:
    """Panel-driven hires (Part 5's key_override) always win outright —
    the Panel already made a specific, informed choice. Otherwise return
    EXACTLY `worker_count` account names, cycling through the role's eligible
    accounts with the keys of its preferred pool first (the pool of the first
    model of its slot, then the next model's pool, and so on). With fewer
    accounts than workers the keys repeat: they are hints (PD-11), and the
    balancer picks the real key at call time.

    role_tag selects which accounts are eligible: "implementer" for
    agents/code_writers.py, "content_writer" for
    agents/content_adapter_pool.py, and so on for any future pool. A
    role_tag can safely overlap accounts with another tag.

    A `worker_count` of zero or less returns an empty list. An empty eligible
    pool still raises, as before.

    session_id/agent_name: NEW — CO4 patch 3, both optional. Only used
    for the "worker_pool_selection" event emitted below when the real
    rotation actually runs. Deliberately NOT emitted on the key_override path
    just below: that's the Panel's own explicit choice, not a rotation
    decision. emit_event() is already a no-op when session_id is None, so
    callers that don't pass one (there are several — see agents/reviewer.py,
    agents/extraction_table_builder.py etc., which have their own private
    _select_workers() and never touch this shared one at all) are entirely
    unaffected.
    """
    if key_override:
        return key_override if isinstance(key_override, list) else [key_override]
    pool = _eligible_pool(role_tag)
    if not pool:
        raise RuntimeError(f"worker_pool: no accounts tagged '{role_tag}' in AGENT_CAPABILITIES.")
    ordered = _order_by_preferred_pool(role_tag, pool)
    selected = [ordered[i % len(ordered)] for i in range(max(0, worker_count))]
    emit_event("worker_pool_selection", session_id=session_id, agent=agent_name,
               payload={"role_tag": role_tag, "worker_count": worker_count,
                        "pool_size": len(pool), "selected": selected})
    return selected
