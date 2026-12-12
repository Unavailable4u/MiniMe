"""
tests/integration/test_dynamic_chain_redundancy_gate.py -- Phase 5 of the
reliability overhaul, rewritten in PV-10 of the provider consolidation.

Before PV-10 this file replayed one incident through the public API: "most Groq
keys cooling down right before `technical_writer` ran", which used to leave
build_fallback_chain("technical_writer") returning a single-entry, all-Groq
chain (a crash waiting to happen the moment that one account also failed). The
fix then was a quota- and headroom-ranked account pool plus a "force a second
organisation" post-pass.

PV-10 replaced the ranking with the model catalog: a role's chain is its slot's
preferred models followed by EVERY other catalog model (the tail rule, PD-11),
whatever the quota state is. The intent of the three tests survives, restated
for that design, still through the real public entry point:

  * a Groq cascade (quota_status saying most Groq keys are cooling down) can no
    longer produce an all-Groq chain: the chain spans several providers;
  * a step cap keeps the LEADING steps of that same chain, and two steps already
    span two providers (the old "force a second org" guarantee, now cross-provider);
  * quota_status, and any live headroom, no longer reorder anything: the chain
    is the same whatever the signals say.

No test calls a provider.
"""
import os
from unittest import mock

import pytest

from eo import dynamic_chain
from eo import model_catalog as mc

ROLE = "technical_writer"  # not in ROLE_TO_SLOT yet (PV-11 maps it): runs on `work`

# The old incident's snapshot: three of the four Groq accounts cooling down.
QUOTA_STATUS = {
    "GROQ_API_KEY": {"cooling_down": True, "pct": 0.95},
    "GROQ_API_KEY_6": {"cooling_down": True, "pct": 0.90},
    "GROQ_API_KEY_7": {"cooling_down": True, "pct": 0.88},
    "GROQ_RESERVE_1": {"cooling_down": False, "pct": 0.70},
    "MISTRAL_API_KEY": {"cooling_down": False, "pct": 0.10},
}


@pytest.fixture(autouse=True)
def _env():
    """No key variable from the developer's shell; one fresh warn-once set."""
    clean = {
        name: value for name, value in os.environ.items()
        if not name.startswith(("PROD_", "DEV_")) and name not in {"MINIME_USE_DEV_KEYS", "PERPLEXITY_API_KEY"}
    }
    with mock.patch.dict(os.environ, clean, clear=True), mock.patch.object(mc, "_WARNED", set()):
        yield


def test_build_fallback_chain_survives_groq_cascade_with_natural_spread():
    """The plan's own acceptance line, restated: with most Groq keys cooling down
    the chain still reaches other providers, and it is not the single-entry
    all-Groq chain of the incident."""
    chain = dynamic_chain.build_fallback_chain(ROLE, quota_status=QUOTA_STATUS)

    providers = [step["provider"] for step in chain]
    assert len(chain) >= 2
    assert providers[0] == "groq"      # the work slot prefers gpt-oss-120b
    assert any(p != "groq" for p in providers), (
        f"chain never left Groq: {chain!r} -- this is exactly the single-org chain of the incident"
    )
    assert len(set(providers)) >= 2


def test_build_fallback_chain_keeps_the_leading_steps_when_max_steps_caps_it():
    """max_steps=1 is the literal single-entry shape of the incident; it is now an
    explicit choice of the caller and returns the slot's preferred model. Two
    steps already span two providers, so a short chain is no longer all-Groq."""
    full = dynamic_chain.build_fallback_chain(ROLE, quota_status=QUOTA_STATUS)

    one = dynamic_chain.build_fallback_chain(ROLE, quota_status=QUOTA_STATUS, max_steps=1)
    two = dynamic_chain.build_fallback_chain(ROLE, quota_status=QUOTA_STATUS, max_steps=2)

    assert one == full[:1]
    assert one[0]["model"] == mc.MODELS[mc.SLOTS[mc.DEFAULT_SLOT][0]]["id"]
    assert two == full[:2]
    assert len({step["provider"] for step in two}) == 2


def test_build_fallback_chain_ignores_quota_and_live_headroom(monkeypatch):
    """The old test proved that live headroom beat daily quota when two accounts
    tied. There is no ranking any more: whatever quota_status says, and whatever
    the headroom helper (left in place until PV-15) would answer, the public chain
    is the same."""
    calm = {"PROD_GROQ_120B_KEY_1": {"cooling_down": False, "pct": 0.0}}
    stormy = {"PROD_GROQ_120B_KEY_1": {"cooling_down": True, "pct": 1.0}}
    monkeypatch.setattr(dynamic_chain, "_headroom_score", lambda key: 1.0)

    assert (dynamic_chain.build_fallback_chain(ROLE, quota_status=calm)
            == dynamic_chain.build_fallback_chain(ROLE, quota_status=stormy)
            == dynamic_chain.build_fallback_chain(ROLE))
