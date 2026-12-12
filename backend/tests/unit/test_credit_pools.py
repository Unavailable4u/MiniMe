"""PV-06: the monthly credit pools in config/plans.json (not key pools).

The guide's method: "recompute, do not guess". Basic is 4.0M Standard-class tokens
a month; Free promises 0.30M. Split 70% input / 30% output (the rulebook's worker
split), mix 45% gpt-oss-120b, 15% gpt-oss-20b, 25% Haiku 5.5 (up to 100K prompt),
15% Gemini 3.1 Flash-Lite, no cache discount (conservative). The blended price per
million tokens comes from the SHIPPED price rows, so a price edit that is not
followed by a pool edit fails here. The mix is an ASSUMPTION; PV-19's canary
replaces it with the real routing mix.

No database is touched (eo.plans reads only its JSON file here).
"""
import json
from pathlib import Path

import pytest

from eo import credits, plans
from utils import llm_client

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
PLANS_JSON = BACKEND_DIR / "config" / "plans.json"

MIX = [  # (provider, model, share of tokens)
    ("groq", "openai/gpt-oss-120b", 0.45),
    ("groq", "openai/gpt-oss-20b", 0.15),
    ("anthropic", "claude-haiku-5-5", 0.25),
    ("gemini", "gemini-3.1-flash-lite", 0.15),
]
INPUT_SHARE, OUTPUT_SHARE = 0.70, 0.30
BASIC_TOKENS_M, FREE_TOKENS_M = 4.0, 0.30


@pytest.fixture(autouse=True)
def _real_config(monkeypatch):
    monkeypatch.delenv("CREDITS_CONFIG_PATH", raising=False)
    monkeypatch.delenv("PLANS_CONFIG_PATH", raising=False)
    credits.reload_config()
    plans.reload_config()
    yield
    credits.reload_config()
    plans.reload_config()


def blended_usd_per_million() -> float:
    assert sum(share for *_, share in MIX) == pytest.approx(1.0)
    total = 0.0
    for provider, model, share in MIX:
        p = credits.prices_for(provider, model)                  # short tier, no cache discount
        assert p.known, (provider, model)
        total += share * (INPUT_SHARE * p.input + OUTPUT_SHARE * p.output)
    return total


def test_the_mix_is_priced_from_the_four_shipped_rows():
    # 0.45 x 0.444 + 0.15 x 0.227 + 0.25 x 0.22 + 0.15 x 0.625
    assert blended_usd_per_million() == pytest.approx(0.3826, abs=1e-4)


def test_basic_pool_is_four_million_tokens_at_the_blended_price():
    expected = round(BASIC_TOKENS_M * blended_usd_per_million() * plans.credits_per_usd())
    assert expected == 1530
    assert plans.pool_for("basic") == expected


def test_free_pool_keeps_the_300k_token_promise():
    needed = FREE_TOKENS_M * blended_usd_per_million() * plans.credits_per_usd()
    assert plans.pool_for("free") == round(needed) == 115
    tokens_m = plans.pool_for("free") / plans.credits_per_usd() / blended_usd_per_million()
    assert tokens_m >= FREE_TOKENS_M - 0.005


def test_moderate_and_ultimate_are_untouched():
    """PD-6: pool sizes change for new subscribers first, and only Basic and Free
    are recomputed in PV-06."""
    assert plans.pool_for("moderate") == 7110
    assert plans.pool_for("ultimate") == 20730


def test_pools_are_whole_credits_and_credits_per_usd_is_unchanged():
    assert plans.credits_per_usd() == 1000
    for key, plan in json.loads(PLANS_JSON.read_text(encoding="utf-8"))["plans"].items():
        assert float(plan["credit_pool"]).is_integer(), key


def test_the_plans_notes_name_the_recompute_and_its_assumed_mix():
    text = " ".join(json.loads(PLANS_JSON.read_text(encoding="utf-8"))["_notes"])
    assert "PV-06" in text and "45%" in text and "2026-12-10" in text


def test_basic_gate_total_stays_under_the_45_percent_limit():
    """Guide gate: LLM at cap + search + images + TTS + sandbox, against the $7.31
    local price. Search is $0.005 per Perplexity request; 50 searches at one
    request each, or at three requests each (the PV-05 staging measurement)."""
    llm = plans.pool_for("basic") / plans.credits_per_usd()
    other = 0.27 + 0.32 + 0.07
    for searches_cost in (50 * 0.005, 50 * 3 * 0.005):
        assert (llm + other + searches_cost) / 7.31 < 0.45


def test_basic_gate_break_even_is_about_220_perplexity_requests_a_month():
    """PV-05 found that one uncached part-price lookup is 6 to 8 Perplexity
    requests, not 1. At $0.005 a request the gate fails past this many requests a
    month; if every one of a Basic user's 50 searches were an uncached part lookup
    (300 to 400 requests) it would fail, so the real mix has to be measured in
    PV-19 (eo/price_cache.py makes repeats free)."""
    llm = plans.pool_for("basic") / plans.credits_per_usd()
    room = 0.45 * 7.31 - (llm + 0.27 + 0.32 + 0.07)
    assert round(room / 0.005) == 220          # 219.9
    assert 50 * 6 > 220 and 50 * 8 > 220
