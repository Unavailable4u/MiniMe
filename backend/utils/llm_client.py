"""
utils/llm_client.py — replaces utils/gemini_client.py entirely.

OpenRouter is not used anywhere in this system (per the v5 Master
Blueprint correction). GitHub Models was used here too until its full
retirement on 2026-07-30 (quota-reality fix, §4) -- every chain that
stepped through it has since been moved onto a different provider or had
that step removed outright; nothing in this module routes to it anymore.
This module provides one generic generate_text() function that any agent
can call with its own ordered fallback chain, drawn from: Groq,
Mistral, Gemini, HuggingFace, Cloudflare Workers AI, and (PV-02) Anthropic.

Each agent defines its own chain as a list of steps. Most providers
(groq, openrouter, mistral, gemini, huggingface) are OpenAI-SDK-shaped
and use "key_env":

    CHAIN = [
        {"provider": "groq", "model": "openai/gpt-oss-120b", "key_env": "GROQ_API_KEY"},
        {"provider": "groq", "model": "qwen/qwen3.6-27b", "key_env": "GROQ_API_KEY"},
        {"provider": "openrouter", "model": "openrouter/free", "key_env": "OPENROUTER_API_KEY_9"},
    ]

Anthropic (PV-02, provider "anthropic") is the one native-SDK provider: the
`anthropic` package, not the OpenAI shape. A step is the usual
{"provider": "anthropic", "model": "claude-haiku-5-5", "key_env": ...} plus
an optional "effort" ("low" / "medium" / "high", default "medium"), and
"max_tokens", "timeout" and "json_mode" like any other step. Its own
functions (_call_anthropic_step / _stream_anthropic_step) never send
temperature, top_p, top_k, an assistant prefill or a `thinking` parameter,
which Haiku 5.5 rejects or does not need; only "text" content blocks are
read; max_tokens carries extra room for hidden thinking (see
_anthropic_max_tokens_for). The client is built with max_retries=0 so this
module stays the only place that retries. No chain selects it before PV-09.

Cloudflare Workers AI is a plain REST call needing two credentials, so
its step shape is different -- "account_id_env" and "token_env" instead
of a single "key_env":

    CHAIN = [
        {"provider": "cloudflare", "model": "@cf/meta/llama-3.3-70b-instruct-fp8-fast",
         "account_id_env": "CLOUDFLARE_ACCOUNT_ID_4", "token_env": "CLOUDFLARE_API_KEY_4"},
    ]

generate_text() walks the chain in order, moving to the next step only on
a rate-limit / server / transient error. A prompt or parsing error does NOT
fall through to the next provider — that would just mean the next provider
fails the same way, and it masks real bugs.

CLOUDFLARE CAVEAT (read before relying on this for usage tracking): as of
this writing, Cloudflare Workers AI's REST response does not reliably
include a token-usage field the way the three OpenAI-compatible providers
do. _call_cloudflare_step() below checks for a "usage" object in the
response and uses it if present, but on many models/accounts it will be
absent -- in that case _log_usage() (Part 6.7) silently logs nothing for
that call, same as it already does for any call with no usage object.
This means a Cloudflare-only chain may show zero token count in the
dashboard even though real calls succeeded. Verify against your actual
account/model before assuming Cloudflare rows in the dashboard are
complete -- request counts may be the more reliable Cloudflare signal
for now, not token counts.

Notebooks Chat-First refinement, Phase 2 step 2.1 findings -- which
provider(s) support OpenAI-style tool calling ("tools"/"tool_choice" in
the request, "tool_calls" in the response), checked against the actual
models each chain is pinned to today, not just the provider in the
abstract:

  - Groq: yes, full tools/tool_choice/tool_calls, including parallel
    tool calls. openai/gpt-oss-120b and qwen/qwen3.6-27b (the models
    most chains use now that llama-3.3-70b-versatile is decommissioned)
    support it.
  - Mistral: yes. mistral-medium-latest (the model most chains use) is
    on Mistral's own confirmed tool-calling model list.
  - Gemini: yes, natively documented on the OpenAI-compat endpoint
    _get_gemini() already points at. gemini-3.6-flash/
    gemini-3.1-flash-lite (the chain models) are current-gen.
  - HuggingFace router: yes, but support is per-model/per-backend, not
    router-wide -- openai/gpt-oss-120b:fastest (the model
    generic_worker.py actually uses) is HF's own documented example
    model for tool calling, so it's a safe bet; don't assume it holds
    for every other router model without checking.
  - Cloudflare Workers AI: yes -- llama-3.3-70b-instruct-fp8-fast (the
    chain model) is tagged "Function calling" in Cloudflare's own model
    docs, with a "tools" field in the same
    {type: "function", function: {name, description, parameters}}
    shape the other five use.

Two gaps this leaves for Phase 2 step 2.2 (converting the capability
manifest into a tools array) and beyond, not yet addressed by anything
in this module:
  1. _call_step() (groq/mistral/gemini/huggingface) doesn't
     pass "tools" into client.chat.completions.create(...) today, and
     only ever reads choice.message.content -- it has no path back for
     choice.message.tool_calls.
  2. _call_cloudflare_step() is a bigger gap: it's a raw REST call, so
     it needs an actual "tools" key built into its `payload` dict (not
     just threaded through, like the SDK-shaped path above), and a
     return path for a tool-call response -- right now it only ever
     reads result.get("response", "") as plain text and has no
     tool_calls handling at all.
"""

import asyncio
import json
import logging
import os
import re
import sys
import threading
import time
from datetime import UTC, date, datetime

import requests
from anthropic import Anthropic
from anthropic import APIStatusError as AnthropicAPIStatusError
from anthropic import RateLimitError as AnthropicRateLimitError
from groq import APIStatusError as GroqAPIStatusError
from groq import Groq
from groq import RateLimitError as GroqRateLimitError
from openai import APIStatusError as OpenAIAPIStatusError
from openai import OpenAI
from openai import RateLimitError as OpenAIRateLimitError

from eo import credits as _credits  # PV-06: long-prompt tier for _compute_cost_usd()
from eo import db as _call_log_db
from eo import model_catalog as _model_catalog  # PV-02: api_key() reader, Anthropic output cap
from eo import run_settings as _run_settings  # PV-08: which run mode is this call part of
from eo import usage_ledger as _usage_ledger  # NEW — S01: shared usage ledger hook, see _record_usage_ledger()
from eo.tracing import get_tracer, truncate_for_trace
from memory.bus import incr as bus_incr
from memory.bus import read as bus_read
from memory.bus import write as bus_write
from relay.emitter import emit_event

# Phase 3 (reliability_overhaul_plan.md §PHASE 3) -- rate_ledger.py's
# QUOTA_CONFIG lookup (_tpm_limit_for) imports *this* module lazily,
# inside a function, specifically to avoid a circular import once this
# module imports rate_ledger at load time (see rate_ledger.py's own
# comment on _tpm_limit_for). Safe to import at module level here as
# long as that stays one-directional.
from utils import rate_ledger

# Part 26 §4 re-export: embed_text() used to be defined directly in this
# module, but eo/routing_memory.py wanted it without the heavy groq/
# openai SDK imports above, so it now lives in
# utils/embedding.py (zero heavy imports) and this is just a re-export
# so existing callers can keep doing `from utils.llm_client import
# embed_text` / `embed_text_with_fallback` (agents/memory_search.py,
# agents/duplication_checker.py, agents/source_quality_flagger.py,
# eo/knowledge_graph.py, eo/semantic_cache.py). Not used directly in
# this file, hence the noqa.
from utils.embedding import embed_text, embed_text_with_fallback  # noqa: F401

# Phase 3d (§PHASE 3, "If NOT OK" / exception-path dispatch) -- the error
# taxonomy Phase 1 built. Replaces the old single _TRANSIENT_ERRORS +
# _is_request_too_large_error() dispatch in generate_text()'s except
# blocks below with the five-bucket recovery table classify_error()'s
# own docstring documents; see llm_errors.py's module docstring for the
# full table this dispatch must respect.
from utils.llm_errors import ErrorBucket, classify_error

# D1 audit fix -- see eo/executor.py's matching _trace_logger; same
# TRACE_EXPORT_FAILED marker convention so tracing-side failures from
# either module are greppable together.
_trace_logger = logging.getLogger("eo.tracing")

# Quota-reality fix, §1 — replaces the old flat per-provider dict. Three
# separate bugs that one flat number hid:
#   1a. get_quota_snapshot() was comparing TOKEN usage against a number
#       documented (and used below) as a REQUEST-per-day ceiling.
#   1b. One number per provider can't represent reality -- every model
#       has its own RPM/RPD/TPM/TPD, and this repo mixes several models
#       per provider.
#   1c. The old numbers (14400 for groq/cerebras) were never right for
#       the models actually in use -- llama-3.3-70b-versatile (now
#       decommissioned by Groq; replaced by openai/gpt-oss-120b and
#       qwen/qwen3.6-27b below) had a real RPD of 1,000, not 14,400
#       (that figure belongs to llama-3.1-8b-instant, which nothing
#       here calls).
# Per-model, per-provider now. get_quota_snapshot() resolves which model
# a given key_id actually used today (from the usage record itself, or a
# fallback) and looks up QUOTA_CONFIG[provider][model] -- see
# eo/quota_sentinel.py.
QUOTA_CONFIG = {
    "groq": {
        # confirmed against the account's Free Plan Limits page, 2026-07-30
        "llama-3.3-70b-versatile": {"rpm": 30, "rpd": 1000,  "tpm": 12000, "tpd": 100000},
        "llama-3.1-8b-instant":    {"rpm": 30, "rpd": 14400, "tpm": 6000,  "tpd": 500000},
        "qwen/qwen3.6-27b":        {"rpm": 30, "rpd": 1000,  "tpm": 8000,  "tpd": 200000},
        "openai/gpt-oss-120b":     {"rpm": 30, "rpd": 1000,  "tpm": 8000,  "tpd": 200000},
        # Bug fix (2026-09-13, SGA-latency audit #2): openai/gpt-oss-20b
        # was completely absent from QUOTA_CONFIG despite eo/sga.py now
        # using it as SGA's PRIMARY model (promoted for its ~2x Groq
        # throughput over gpt-oss-120b/qwen3.6-27b) -- same failure mode
        # already fixed once below for gpt-oss-safeguard-20b: with no
        # entry here, _gating_mode_for()/_tpm_limit_for() have nothing
        # to gate on, the ledger fails open, and the app stops
        # self-throttling until Groq's own API starts 413ing it instead
        # -- which would then force every SGA call back onto the
        # (slower) gpt-oss-120b fallback anyway, quietly undoing the
        # whole point of this promotion.
        #
        # UNVERIFIED PLACEHOLDER, not a confirmed figure -- unlike the
        # entries above (each individually checked against this
        # account's Free Plan Limits page on 2026-07-30), this reuses
        # gpt-oss-120b's confirmed numbers as a same-tier stand-in
        # (mirroring how gpt-oss-safeguard-20b's entry below was added),
        # since gpt-oss-20b's actual free-tier ceiling for THIS account
        # hasn't been checked. Being a smaller/cheaper model, its real
        # limit may well be higher (undercounting here just means
        # sending fewer requests than necessary, fails safe) -- but
        # confirm against the dashboard and correct this before
        # trusting it as a real ceiling.
        "openai/gpt-oss-20b":      {"rpm": 30, "rpd": 1000,  "tpm": 8000,  "tpd": 200000},
        # Root-cause audit fix (2026-08-27): this model was completely
        # absent from QUOTA_CONFIG, so _gating_mode_for()/_tpm_limit_for()
        # had nothing to gate on and every call through output_guard.py's
        # content-safety check failed open at the ledger, only to then
        # 413 at Groq's actual (identical) tpm ceiling. Same figures as
        # the account's Free Plan Limits page, 2026-07-30 confirmation
        # that covered the other groq entries above.
        "openai/gpt-oss-safeguard-20b": {"rpm": 30, "rpd": 1000, "tpm": 8000, "tpd": 200000},
        # "qwen/qwen3-32b" deliberately absent -- not in the current live
        # model list at all (see the reality guide §3). Don't add a number
        # for a model that may already be 404ing.
    },
    "gemini": {
        # confirmed against Google AI Studio > Rate Limit page, 2026-07-30.
        # gemini-2.5-pro / gemini-3.1-pro deliberately absent -- 0/0 on the
        # free tier (paid-only). Never wire either into a free-tier key's
        # chain; it will fail every time, not just on exhaustion.
        "gemini-3.6-flash":      {"rpm": 5,  "rpd": 20,    "tpm": 250000},
        "gemini-3.1-flash-lite": {"rpm": 15, "rpd": 500,   "tpm": 250000},
        "gemini-3.5-flash-lite": {"rpm": 15, "rpd": 500,   "tpm": 250000},
        "gemma-4-31b":           {"rpm": 30, "rpd": 14400, "tpm": 16000},
        # NOTE: same model family as the "gemma-4-31b" name used
        # elsewhere, different provider/base_url -- verify the exact
        # model id string Gemini's OpenAI-compat layer expects before
        # wiring it into a CHAIN.
    },
    "mistral": {
        # confirmed against admin.mistral.ai > Limits, 2026-07-30. Mistral
        # publishes RPS/TPM, not RPD -- no daily figure to put here
        # honestly, so "rpd" is deliberately absent for both entries
        # below; get_quota_snapshot() treats a missing "rpd" as "no
        # verified daily number" the same way a missing provider does.
        "mistral-large-latest":  {"rps": 0.07, "tpm": 250000},   # ~ mistral-large-2512
        "mistral-medium-latest": {"rps": 0.83, "tpm": 25000},
    },
    "cloudflare": {
        # confirmed via dash.cloudflare.com > AI > Workers AI > Usage,
        # 2026-07-30: "Daily usage (resets at 00:00 UTC) - Neurons used
        # today: 0/10k". Ceiling only -- unit is neurons, not
        # requests/tokens like every other entry above, so
        # get_quota_snapshot() has a dedicated neurons-aware branch for
        # this provider rather than reusing the requests-based math.
        #
        # Patch I.2 follow-up (real gating, not just reporting):
        # "neurons_rpd" alone was never enough to actually GATE a
        # cloudflare call -- rate_ledger._gating_mode_for() only branched
        # on "tpm" (tokens mode) or "rpm"/"rpd" (requests mode), so both
        # entries below used to fail open regardless of what
        # "neurons_rpd" said; it was read solely by
        # quota_sentinel.get_quota_snapshot()'s dashboard branch. That's
        # fixed now: rate_ledger.py has a real "neurons" gating mode, and
        # both entries below now also carry their verified per-token
        # neuron rates (neurons_per_m_input_tokens/
        # neurons_per_m_output_tokens), confirmed live against
        # developers.cloudflare.com/workers-ai/platform/pricing/
        # ("LLM model pricing" table), 2026-08-26 -- the ONLY per-call
        # cost signal Workers AI actually publishes; there's no
        # x-ratelimit-* header on its REST responses (see
        # _call_cloudflare_step()'s own docstring), so this is what
        # rate_ledger._estimate_neurons() multiplies a pre-flight token
        # estimate by to get a real neuron estimate to gate on.
        "@cf/meta/llama-3.3-70b-instruct-fp8-fast": {
            "neurons_rpd": 10000,
            "neurons_per_m_input_tokens": 26668,
            "neurons_per_m_output_tokens": 204805,
        },
        # Patch I.2: reviewer.py's cloudflare step actually calls
        # "@cf/meta/llama-3.1-8b-instruct" (see reviewer.py's own
        # CLOUDFLARE_MODEL comment), a different model that had no entry
        # here -- previously flagged, not fixed. Same 10k/day BUDGET
        # figure as the entry above: Workers AI's neuron ceiling is
        # account-wide, not per-model (confirmed
        # developers.cloudflare.com/workers-ai/platform/pricing/: "Our
        # free allocation allows anyone to use a total of 10,000 Neurons
        # per day"), and dash.cloudflare.com > AI > Workers AI > Usage
        # confirms every account on the free tier gets the same "Neurons
        # used today: 0/10k" ceiling regardless of which model it calls
        # -- this isn't a second, independently-sourced BUDGET number,
        # it's the same free-tier ceiling applied to reviewer.py's
        # account (CLOUDFLARE_ACCOUNT_ID_2). The PER-TOKEN rates below
        # ARE independently sourced, though -- this is a different model
        # with its own real cost, cheaper per output token than
        # fp8-fast's 70b figure above (see the pricing table: this is
        # the un-quantized 8b model, not the fp8-quantized 70b one; don't
        # assume the smaller model name means a smaller per-token rate,
        # check the table). If reviewer.py's account is ever moved to a
        # paid Workers AI plan with a different BUDGET ceiling, update
        # "neurons_rpd" here specifically -- it no longer has to move in
        # lockstep with the fp8-fast entry above once that happens; the
        # per-token rates are independent of plan tier either way.
        "@cf/meta/llama-3.1-8b-instruct": {
            "neurons_rpd": 10000,
            "neurons_per_m_input_tokens": 25608,
            "neurons_per_m_output_tokens": 75147,
        },
    },
    # "github" -- retiring/retired, see the reality guide §4. Left out of
    # this rewrite deliberately rather than given a fresh per-model
    # number now.
    # Patch I.2: "huggingface" (chat, via the router) is still not a
    # request-count product -- it's a monthly CREDIT pool ($0.10/month
    # free tier), so an "rpd"/"rpm"/"tpm" style number here would be a
    # unit fabrication no matter what went in it (see the reality guide
    # §5). Previously this was simply absent from QUOTA_CONFIG, which is
    # indistinguishable at a glance from "nobody's gotten around to
    # sourcing this provider's real limits yet." Made explicit instead:
    # the string sentinel below (as opposed to every other provider's
    # dict-of-models value) means "deliberately ungated, verified no
    # metered ceiling exists" -- rate_ledger._config_for() and
    # eo.quota_sentinel.get_quota_snapshot() both special-case this
    # sentinel so a future audit of this table can tell "intentionally
    # unmetered" apart from "missing data" at every call site that reads
    # QUOTA_CONFIG, not just here in a comment.
    "huggingface": "unmetered_credit_pool",
    "openrouter": {
        # OR-1b (reliability_overhaul_plan.md). No "tpm"/"tpd" here,
        # deliberately -- OR-1's live header check (test_openrouter.py)
        # confirmed OpenRouter never sends x-ratelimit-* headers on any
        # model, and its own docs describe the free tier as a REQUEST
        # count ceiling (not token-based) in the first place, so a "tpm"
        # entry would be fabricating a number nothing actually enforces.
        # rate_ledger._gating_mode_for() reads the absence of "tpm" here
        # as the signal to gate this provider on request count instead
        # (OR-1d) -- don't add a "tpm" figure later without re-checking
        # that function's docstring, it would silently switch this
        # provider back to token-based gating.
        #
        # rpm=20, rpd=50 confirmed against OpenRouter's published free-tier
        # limits as of 2026-08-23 (per-key, applies at $0 account balance):
        # 20 requests/minute, 50 requests/day. Buying >=$10 of credit once
        # raises the DAILY figure to 1000 (the per-minute 20 rpm cap is
        # fixed regardless of credit) -- if/when this account's balance
        # changes, update "rpd" here to match, or the ledger will start
        # blocking calls the account could actually still make.
        #
        # "openrouter/free" is OpenRouter's own auto-router across
        # whatever free models are currently live (see llm_client.py's
        # OPENROUTER_BASE_URL comment for why CHAINs should route through
        # this rather than a pinned "<vendor>/<model>:free" slug -- two
        # different pinned slugs 404'd within one debugging session).
        # Limits are enforced per underlying model in principle, but this
        # codebase has no way to know in advance which model the router
        # will pick for a given call, so key_id-level rpm/rpd here is the
        # best available approximation, not a per-model guarantee.
        "openrouter/free": {"rpm": 20, "rpd": 50},
    },
}

# Quota-reality fix, §4 (2026-07-30): GitHub Models retired in full --
# GITHUB_MODELS_BASE_URL and _get_github() below are removed as part of
# this same pass, now that no CHAIN anywhere in the repo still steps
# through "github".

# Mistral La Plateforme is also OpenAI-SDK-compatible (same trick as
# GitHub Models above) -- added so documentation_agent.py / final_qa.py
# can route through generate_text() instead of hand-rolling their own
# OpenAI client, which is the only way their calls get usage-logged.
MISTRAL_BASE_URL = "https://api.mistral.ai/v1"

# Gemini's OpenAI-compatibility layer -- same trick again. Confirmed
# current against Google's own OpenAI-compatibility docs at wiring time;
# Google has iterated on this path before, so re-verify against
# https://ai.google.dev/gemini-api/docs/openai if calls start 404ing.
# Trailing slash matters -- Google's own examples include it.
GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"

# Hugging Face's Inference Providers router -- also OpenAI-SDK-compatible,
# but unlike Gemini/Mistral/GitHub its `model` string isn't just a bare
# model id: HF fans one id out across multiple backend providers
# (Cerebras, Together, Fireworks, etc.), so you address a specific one
# with "<repo_id>:<provider>" (e.g. "openai/gpt-oss-120b:cerebras"), or
# let HF pick for you with the "<repo_id>:fastest"/":cheapest"/":auto"
# suffix. A bare repo id with no suffix works but is under-specified --
# always use a suffix in this codebase's CHAINs so the choice is explicit
# and reproducible, not whatever HF's default happened to be that day.
# GET https://router.huggingface.co/v1/models (Bearer $HUGGINGFACE_API_KEY)
# lists what's actually live right now -- re-check there if a model:provider
# pair below starts 404ing, HF's provider roster shifts over time.
HF_ROUTER_BASE_URL = "https://router.huggingface.co/v1"

# OpenRouter -- also OpenAI-SDK-compatible (same base_url trick as
# Mistral/Gemini/HF above), added per reliability_overhaul_plan.md OR-1a.
#
# OR-1's manual header check (test_openrouter.py) confirmed OpenRouter never
# sends x-ratelimit-* headers on chat completions, on any model tried --
# unlike groq/mistral/gemini, so record_headroom() will just get an
# empty `headers` back for this provider every time. That's expected, not a
# bug; the request-count-based gating this implies is a separate rate_ledger
# extension (OR-1c note in the plan) and is NOT part of this patch.
#
# Also per OR-1's live testing: OpenRouter's free-model roster rotates fast
# enough that hardcoding any specific "<vendor>/<model>:free" slug is not
# safe -- two different slugs 404'd within the same debugging session.
# CHAINs in this codebase should route through "openrouter/free" (OpenRouter's
# own auto-router across whatever free models are currently live) rather than
# a pinned slug. See _call_step()'s _is_openrouter_reasoning_guard branch
# below for the failure mode that showed up under that router (a reasoning
# model silently burning the whole max_tokens budget on hidden reasoning,
# returning empty text with finish_reason == "length").
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"

# Bug fix (2026-09-13, SGA Groq-latency audit): _call_step()'s reasoning
# suppression used to be gated to `provider == "openrouter"` only (see
# the _is_openrouter_reasoning_guard branch below). Every Groq-hosted
# model this codebase calls directly -- openai/gpt-oss-120b/20b and
# qwen/qwen3.6-27b -- is ALSO a reasoning model that thinks by default
# on Groq (confirmed against console.groq.com/docs/reasoning), and that
# branch never fired for provider == "groq", so every direct-Groq call
# was silently paying for hidden chain-of-thought tokens even on a
# trivial "Hi." Those reasoning tokens count fully against the model's
# tpm budget (see QUOTA_CONFIG above), so this was also the likely
# hidden driver of ledger-gate waits on calls that looked "fresh."
#
# Groq's reasoning_effort values are model-specific, not a single
# on/off switch:
#   - Qwen 3.x models (console.groq.com/docs/reasoning, "Options for
#     Reasoning Effort (Qwen 3.6 27B)") expose a real "none" that fully
#     disables reasoning-token generation.
#   - GPT-OSS 20B/120B only expose "low"/"medium"/"high" -- there is no
#     "none" for this family. "low" is the closest thing to "off" Groq
#     allows; default (unset) is "medium".
# Models not in this map (llama-3.x -- now Enterprise-only per Groq's
# 2026-08-16 free/developer-tier deprecation, mistral, gemini) don't
# support the parameter at all and must be left untouched; sending it
# to a model that doesn't recognize it is a 400, not a no-op.
_GROQ_REASONING_EFFORT_BY_MODEL = {
    "qwen/qwen3.6-27b": "none",
    "qwen/qwen3.8-27b": "none",
    "openai/gpt-oss-120b": "low",
    "openai/gpt-oss-20b": "low",
    "openai/gpt-oss-safeguard-20b": "low",
}

_TRANSIENT_SDK_ERRORS = (
    GroqRateLimitError, GroqAPIStatusError,
    OpenAIRateLimitError, OpenAIAPIStatusError,
    # PV-02: the native Anthropic SDK. Its status errors expose the same
    # `.status_code` / `.response.headers` / `.body` that classify_error(),
    # _status_code_from_exc() and _retry_after_seconds() already read, so
    # they flow through the existing error buckets unchanged.
    AnthropicRateLimitError, AnthropicAPIStatusError,
)


class _CloudflareTransientError(Exception):
    """Raised for Cloudflare responses that look retryable (429, 5xx,
    timeout, connection failure) -- kept as its own exception type so it
    can sit in the same _TRANSIENT_ERRORS tuple as the SDK exceptions
    without generate_text() needing to know Cloudflare uses requests
    instead of an SDK under the hood."""


_TRANSIENT_ERRORS = _TRANSIENT_SDK_ERRORS + (_CloudflareTransientError,)


class _StepUnwinnableError(RuntimeError):
    """Bug fix (2026-08-28): raised by _ledger_gate()'s unwinnable-step
    fast-fail (2026-08-27 patch) when a step's own estimated input plus
    its resolved max_tokens ceiling already exceeds the model's entire
    tpm budget on its own. That fast-fail correctly avoids burning the
    full _MAX_LEDGER_WAIT_RETRIES/_MAX_LEDGER_WAIT_BUDGET_SECONDS budget
    on a structurally impossible wait -- but until now it was a bare
    RuntimeError raised from inside _run_chain_step()'s per-step retry
    loop with no surrounding try/except, so it propagated straight past
    every later chain step instead of triggering the same "reroute to
    next step" behavior every other _ledger_gate() outcome gets. Giving
    it its own subclass lets _run_chain_step() catch this specific case
    (and only this case) and reroute like the "reroute" gate action
    already does, while still letting it escape unhandled everywhere
    else RuntimeError was never being caught anyway."""


class ChainExhaustedError(RuntimeError):
    """Phase 6a: raised by generate_text() (both the sync and streaming
    paths) ONLY when every provider in the fallback chain has genuinely
    been tried and failed/was unavailable, with no output produced at
    all -- i.e. the two terminal "ran out of chain" raise sites, not
    generate_text()'s other bare-RuntimeError sites.

    Deliberately NOT used for:
      - a step that fails mid-stream after partial output was already
        sent to the caller (that's a real failure mid-flight, not an
        exhausted chain -- content already left the building)
      - a step that fails pre-first-chunk with a non-transient,
        unclassified error (still a real bug; masking it as "chain
        exhausted" would hide it instead of surfacing it)

    Not underscore-prefixed, unlike _CloudflareTransientError/
    _EmptyReasoningBudgetError above -- eo/executor.py's _run_loop()
    (Phase 6b) needs to import and catch this one specifically, so it's
    part of this module's public surface, not an internal implementation
    detail."""

# Fix B (reliability guide, §3 "Fix B"): quota tracking (QUOTA_CONFIG /
# eo/quota_sentinel.py) only ever answered "how many tokens has this
# account used TODAY" -- it had no concept of a provider's own
# retry-after signal (e.g. Groq's 429 body: "Please try again in
# 8m5.568s"), so a short-lived per-minute/per-hour cooldown looked
# identical to "out of tokens until midnight" and benched the account
# for the rest of the day instead of ~8 minutes. The functions below
# extract that signal and write it to the bus as
# cooldown_until:{provider}:{key_id} -- eo/panel.py's _best_match()
# reads it back to skip an account only until its OWN stated window
# clears, not until end of day.
_RETRY_AFTER_TEXT_PATTERN = re.compile(
    r"try again in (?:(?P<hours>\d+)h)?(?:(?P<minutes>\d+)m)?(?P<seconds>[\d.]+)s",
    re.IGNORECASE,
)

# Conservative guess used only when a transient error carries NEITHER a
# Retry-After header NOR Groq-style "try again in ...s" text -- e.g. a
# bare 5xx or a connection timeout with no timing signal at all. Better
# than not recording a cooldown at all (which would let the very next
# call immediately retry the same still-failing account), but this is a
# guess, not a provider-stated number -- keep it short.
_DEFAULT_COOLDOWN_SECONDS = 60.0

# Fix 3 (reliability audit): a 401/403 means the key/project is
# genuinely revoked, suspended, or denied -- not overloaded. It will
# not resolve itself in the ~60s _DEFAULT_COOLDOWN_SECONDS gives every
# other transient error. Before this fix, a broken key like this got
# the exact same short cooldown as a normal 429, came back into
# _best_match()'s candidate pool a minute later, and failed the same
# way again -- silently burning a chain slot on every call that
# happened to land on it. Giving these a much longer cooldown instead
# means a genuinely dead key stops being retried until someone's
# actually fixed it (or this cooldown expires and it gets one more
# chance), rather than every ~60 seconds.
_PERMANENT_ERROR_STATUS_CODES = {401, 403}
_PERMANENT_ERROR_COOLDOWN_SECONDS = 6 * 60 * 60.0  # 6 hours


def _status_code_from_exc(exc):
    """Best-effort extraction of the HTTP status code an SDK exception
    carries. Groq/OpenAI's APIStatusError subclasses all expose
    this directly as exc.status_code (confirmed against both SDKs'
    own _exceptions.py source); fall back to exc.response.status_code
    for anything that only carries it on the underlying response object.
    Returns None if neither is present -- e.g. _CloudflareTransientError,
    which is only ever raised for an already-confirmed-transient case
    (429/5xx/timeout; see _call_cloudflare_step()), so it has no status
    code of its own to check here and correctly falls through to the
    existing Retry-After / default-cooldown handling below."""
    status_code = getattr(exc, "status_code", None)
    if status_code is not None:
        return status_code
    response = getattr(exc, "response", None)
    return getattr(response, "status_code", None) if response is not None else None


def _seconds_from_retry_after_text(message: str):
    """Parses a Groq-style "Please try again in 8m5.568s." (or "5.568s",
    or "1h2m3s") out of an error message's own text. Returns None if the
    pattern isn't present. This is the fallback path -- Groq's API
    doesn't send a Retry-After header, only this phrasing inside the
    message, so string-parsing is the only way to recover the real
    number for this specific provider."""
    if not message:
        return None
    match = _RETRY_AFTER_TEXT_PATTERN.search(message)
    if not match:
        return None
    seconds = float(match.group("seconds"))
    if match.group("minutes"):
        seconds += int(match.group("minutes")) * 60
    if match.group("hours"):
        seconds += int(match.group("hours")) * 3600
    return seconds


def _retry_after_seconds(exc) -> float:
    """Best-effort: how many seconds until it's worth retrying THIS
    account, from whichever signal the failed call actually gave us.
    Tries, in order:
      0. Fix 3 -- if the error's status code is 401/403, skip every
         signal below entirely and return _PERMANENT_ERROR_COOLDOWN_SECONDS.
         A Retry-After header or "try again in Xs" text answers "how
         long until quota resets," which isn't the question a bad/
         revoked key is asking.
      1. A real `Retry-After` response header -- standard for 429s, and
         what the Groq/OpenAI SDKs expose via exc.response.headers when
         the provider sends one.
      2. Groq's own "try again in 8m5.568s" phrasing inside the
         exception's message text (see module note above).
      3. _DEFAULT_COOLDOWN_SECONDS, if neither signal is present.
    """
    if _status_code_from_exc(exc) in _PERMANENT_ERROR_STATUS_CODES:
        return _PERMANENT_ERROR_COOLDOWN_SECONDS

    response = getattr(exc, "response", None)
    if response is not None:
        headers = getattr(response, "headers", None)
        if headers:
            header_value = headers.get("retry-after") or headers.get("Retry-After")
            if header_value:
                try:
                    return float(header_value)
                except (TypeError, ValueError):
                    pass  # some providers send an HTTP-date instead of seconds -- fall through
    parsed = _seconds_from_retry_after_text(str(exc))
    if parsed is not None:
        return parsed
    return _DEFAULT_COOLDOWN_SECONDS


_REQUEST_TOO_LARGE_LIMIT_PATTERN = re.compile(
    r"Limit (?P<limit>\d+), Requested (?P<requested>\d+)", re.IGNORECASE,
)

# Bug fix (2026-08-16): Fix D/D2's original _shrink_prompt_for_retry() cut
# user_content blindly from the end (`user_content[:new_len]`), with no
# idea what was actually IN the tail it was slicing off. For callers like
# agents/hardware_speccer.py's Call 2, the tail is exactly the content the
# call most needs (the finalized parts JSON, then Patch 0.4's hw_ref
# precedent context) -- so a shrink triggered by that same content being
# too large would quietly discard some of it, producing a well-formed but
# starved response (sparse/empty wiring.edges, mech.placements) instead of
# a visible failure.
#
# A caller that has some genuinely optional trailing context (never a
# structural, "the model needs this" part of the prompt) can mark the
# boundary with this sentinel. On a 413, _shrink_prompt_for_retry() drops
# everything after the LAST occurrence of the marker first -- a full,
# cheap, structure-respecting cut -- before ever falling back to
# proportional/blind slicing of what's left. Not caller-specific by
# design: any agent building a "core content + optional context" prompt
# can adopt this the same way hardware_speccer.py does below.
DROPPABLE_CONTEXT_MARKER = "\n\n<<<DROPPABLE_CONTEXT>>>\n\n"


# Bug fix (2026-08-26): even after DROPPABLE_CONTEXT_MARKER handles the
# genuinely optional tail (hw_reference_context), a further shrink on a
# device with enough parts that PRD text + the finalized `parts` JSON
# alone exceeds the model's limit still fell through to the blind
# proportional/flat character cut below -- which can land mid-object
# inside that JSON array. That doesn't fail loudly: the model just
# receives a truncated part entry (a real, valid-looking id string cut
# short, or a part dropped entirely) and produces wiring/mech output
# that references or omits ids based on what it was actually shown.
# Downstream, that is indistinguishable from -- and is a plausible
# second source of -- the Wiring tab's "node not found: undefined"
# crashes (Phase J), since an edge can end up pointing at an id the
# model never actually saw as a complete entry.
#
# A caller whose prompt embeds a JSON array whose elements are
# referenced by id elsewhere downstream (agents/hardware_speccer.py's
# finalized `parts` list, later referenced by wiring.edges) can mark
# the boundary right before that array with this sentinel. On a shrink,
# _shrink_prompt_for_retry() then treats everything before the marker
# as ordinary narrative/framing text (safe to trim first, same as
# trimming a summary) and, only if that alone isn't enough, drops whole
# trailing elements from the parsed array -- never a partial one --
# instead of ever character-slicing the array itself. The array must be
# the last thing in user_content once DROPPABLE_CONTEXT_MARKER's own
# optional tail (if any) has already been removed; see
# _shrink_structured_list_prompt()'s docstring for why a caller with
# both markers still works correctly (DROPPABLE_CONTEXT_MARKER is
# always checked, and drops, first).
STRUCTURED_LIST_MARKER = "\n\n<<<STRUCTURED_JSON_LIST>>>\n\n"

# Minimum fraction of the pre-marker text (PRD/task framing) a shrink is
# allowed to trim down to before giving up on trimming it further and
# moving on to dropping list elements instead. Kept well above zero so a
# heavily-shrunk prompt never loses ALL task context -- an empty prefix
# in front of a bare parts array gives the model nothing to wire the
# parts FOR, which is its own kind of starved, low-quality response.
_STRUCTURED_LIST_PREFIX_FLOOR_RATIO = 0.2


def _target_length_for_shrink(user_content: str, exc) -> int:
    """Shared by the blind character-slice path and
    _shrink_structured_list_prompt(): how long should the shrunk
    user_content be, in total? Parses the provider's own "Limit X,
    Requested Y" figures out of the error message (Groq's actual 413
    body shape) with a 15% safety margin for framing overhead the SDK
    adds on top of raw content length; falls back to a flat 40% cut
    (i.e. keep 60%) if the message doesn't carry those figures. Pure
    computation, no slicing -- callers decide WHERE to cut to reach this
    length."""
    match = _REQUEST_TOO_LARGE_LIMIT_PATTERN.search(str(exc))
    if match:
        limit = int(match.group("limit"))
        requested = int(match.group("requested"))
        if requested > 0 and limit > 0:
            keep_ratio = max(0.1, min(1.0, (limit / requested) * 0.85))
            return max(1, int(len(user_content) * keep_ratio))
    return max(1, int(len(user_content) * 0.6))


def _shrink_structured_list_prompt(user_content: str, exc) -> "str | None":
    """Bug fix (2026-08-26): see STRUCTURED_LIST_MARKER's own comment
    above for why this exists. Returns the shrunk prompt, or None if
    the marker's tail isn't actually a parseable, non-empty JSON list
    (a caller error, or content that changed shape since the marker was
    inserted) -- callers should fall back to the ordinary blind-slice
    path in that case rather than guess.

    Cuts in two stages, stopping as soon as the target length is met:
      1. Trim the marker's PREFIX (ordinary narrative/task text) down
         to as little as _STRUCTURED_LIST_PREFIX_FLOOR_RATIO of its
         original length. This is exactly as safe to lose as any other
         blind-slice candidate -- it's prose, not an id table -- so
         it's spent first.
      2. If trimming the prefix to its floor still isn't enough, drop
         whole trailing elements from the parsed list, one at a time,
         re-measuring after each drop -- never a partial element, so
         every id the model ultimately sees in the array is real and
         complete.
    A list already down to its last single element is never shrunk
    further here (that would risk an empty array); the caller's normal
    same_step_shrinks cap in _handle_transient_error() still applies on
    top of this, same as every other shrink path."""
    prefix, _, tail = user_content.partition(STRUCTURED_LIST_MARKER)
    try:
        parsed_list = json.loads(tail)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(parsed_list, list) or not parsed_list:
        return None

    target_len = _target_length_for_shrink(user_content, exc)
    if target_len >= len(user_content):
        return None  # nothing to do -- let the caller's own guard handle this

    serialized_list = json.dumps(parsed_list)
    current_prefix = prefix
    current_len = len(current_prefix) + len(STRUCTURED_LIST_MARKER) + len(serialized_list)

    # Stage 1: trim the prefix down to its floor.
    prefix_floor = int(len(prefix) * _STRUCTURED_LIST_PREFIX_FLOOR_RATIO)
    if current_len > target_len and len(current_prefix) > prefix_floor:
        deficit = current_len - target_len
        new_prefix_len = max(prefix_floor, len(current_prefix) - deficit)
        current_prefix = current_prefix[:new_prefix_len]
        current_len = len(current_prefix) + len(STRUCTURED_LIST_MARKER) + len(serialized_list)

    # Stage 2: drop whole trailing elements, never a partial one.
    while current_len > target_len and len(parsed_list) > 1:
        parsed_list = parsed_list[:-1]
        serialized_list = json.dumps(parsed_list)
        current_len = len(current_prefix) + len(STRUCTURED_LIST_MARKER) + len(serialized_list)

    shrunk = f"{current_prefix}{STRUCTURED_LIST_MARKER}{serialized_list}"
    if len(shrunk) >= len(user_content):
        return None  # made no real progress -- let the caller fall back
    return shrunk


def _shrink_prompt_for_retry(user_content: str, exc) -> str:
    """Fix D (reliability guide, §3 "Fix D"): before this fix, a 413
    "request too large" was caught by the same _TRANSIENT_ERRORS branch
    as a normal 429 -- it set a cooldown (Fix B) and moved to the next
    chain step, but handed that next step the IDENTICAL, still-oversized
    prompt. If the next step's model has a similar or smaller per-request
    TPM ceiling (common when a chain's steps are same-tier free models,
    as happened here), it fails the exact same way, and the whole chain
    burns out on a request that was never going to fit anywhere --
    ending in "All providers in fallback chain exhausted" even though
    every provider was individually reachable and the real problem was
    request size, not availability.

    Parses the provider's own "Limit X, Requested Y" figures out of the
    error message (Groq's actual 413 body shape -- see the traceback
    that motivated this fix) and truncates user_content to fit under
    that limit, with a safety margin for the system prompt and
    message-framing overhead the SDK adds on top of raw content length.
    Falls back to a flat 40% cut if the message doesn't carry those
    figures (some providers phrase this differently) -- still guarantees
    forward progress instead of repeating the identical failure on every
    remaining chain step.

    Bug fix (2026-08-16): before any of the above, check for
    DROPPABLE_CONTEXT_MARKER. If present, drop everything from the LAST
    marker onward and return just the core content -- a caller-declared
    "safe to lose" region is always preferable to guessing which raw
    characters are safe to cut. This alone is usually enough (optional
    context is what pushed the request over the limit in the first
    place); if a second shrink is still needed on the same step, the
    marker will already be gone from the returned core content, so the
    next call falls through to the structured-list/ratio/flat-cut logic
    below, now operating on the smaller, structurally-intact core only.

    Bug fix (2026-08-26): next, check for STRUCTURED_LIST_MARKER (see
    its own comment above). If present and its tail is a real JSON
    list, shrink via _shrink_structured_list_prompt() instead -- trims
    narrative prefix first, then drops whole trailing list elements,
    but never slices into a real element. Falls through to the blind
    character cut below only if that helper declines (no marker, or the
    tail isn't parseable JSON) -- unchanged behavior for every caller
    that doesn't use this marker."""
    if DROPPABLE_CONTEXT_MARKER in user_content:
        core = user_content.rsplit(DROPPABLE_CONTEXT_MARKER, 1)[0]
        if len(core) < len(user_content):
            return core
    if STRUCTURED_LIST_MARKER in user_content:
        structured_shrink = _shrink_structured_list_prompt(user_content, exc)
        if structured_shrink is not None:
            return structured_shrink
    # _target_length_for_shrink() already folds in the flat-40%-cut
    # fallback for the "no parseable limit/requested figures" case, so
    # target_len below is always a real target, not just the ratio path.
    target_len = _target_length_for_shrink(user_content, exc)
    if target_len < len(user_content):
        return user_content[:target_len]
    return user_content[: max(1, int(len(user_content) * 0.6))]


# Root-cause audit fix, Fix 5 (2026-08-27): floor under which
# _shrink_max_tokens_for_retry() below refuses to shrink further. Keeps a
# retried call requesting a non-trivial completion budget even after
# several shrinks, rather than asymptoting toward a max_tokens so small
# the model can't produce a complete answer at all (which would just
# swap a loud 413 for a silently truncated/empty response -- no better
# than the failure mode this fix exists to close).
_MIN_SHRUNK_MAX_TOKENS = 256


def _shrink_max_tokens_for_retry(max_tokens: "int | None", exc) -> "int | None":
    """Root-cause audit fix, Fix 5 (2026-08-27): companion to
    _shrink_prompt_for_retry() above, called alongside it from the same
    two _handle_transient_error() branches (CONTEXT_LENGTH_EXCEEDED, and
    the unwaitable-by-definition RATE_LIMIT_WINDOW case).

    Root Cause A's fix caps llm_client._max_tokens_for()'s flat defaults
    at a model's real tpm figure WHEN that model has a verified entry in
    rate_ledger's QUOTA_CONFIG -- but for a model added later without one
    (the exact gap Root Cause A's own comment calls out, and the same gap
    Fix 3 closes for openai/gpt-oss-safeguard-20b specifically), that
    function still falls back to the flat, unclamped
    DEFAULT_MAX_TOKENS/REASONING_MODEL_MAX_TOKENS constants -- which can
    alone exceed the model's real per-minute ceiling, the exact failure
    mode that motivated tonight's audit in the first place. Before this
    fix, a 413 caused that way was unrecoverable via retry-in-place:
    _shrink_prompt_for_retry() only ever shrinks user_content, and a
    reserved-completion-budget overage doesn't get smaller no matter how
    short the prompt is (a two-character "hi" 413s identically to a
    2000-word prompt when max_tokens alone is the problem) -- so every
    in-place retry sent the IDENTICAL oversized max_tokens and failed the
    same way, burning the full _MAX_REQUEST_TOO_LARGE_RETRIES budget on
    retries that were never going to succeed before falling through to
    "next step" (or giving up, on the last step).

    Mirrors _target_length_for_shrink()'s own strategy for consistency
    (same regex, same 85%-of-limit safety margin, same flat-cut fallback)
    rather than inventing a second shrink heuristic: parses the
    provider's own "Limit X, Requested Y" figures out of the error
    message when present and scales max_tokens down by the same
    keep_ratio _target_length_for_shrink() would derive from them, since
    a "Requested" figure on a TPM-window 413 reflects prompt tokens PLUS
    the reserved completion budget together -- shrinking max_tokens by
    that same ratio is directly responsive to the actual number the
    provider rejected, not a guess. Falls back to a flat 40% cut (mirrors
    _target_length_for_shrink()'s own fallback) when the message doesn't
    carry those figures. Never shrinks below _MIN_SHRUNK_MAX_TOKENS, and
    never returns a larger value than it was given (a malformed/tiny
    "Limit"/"Requested" pair should not accidentally INCREASE the
    budget). Returns max_tokens unchanged (including None) when
    max_tokens is falsy -- nothing to shrink for a step that never had an
    explicit ceiling to begin with."""
    if not max_tokens:
        return max_tokens
    match = _REQUEST_TOO_LARGE_LIMIT_PATTERN.search(str(exc))
    if match:
        limit = int(match.group("limit"))
        requested = int(match.group("requested"))
        if requested > 0 and limit > 0:
            keep_ratio = max(0.1, min(1.0, (limit / requested) * 0.85))
            shrunk = int(max_tokens * keep_ratio)
            return max(_MIN_SHRUNK_MAX_TOKENS, min(max_tokens, shrunk))
    shrunk = int(max_tokens * 0.6)
    return max(_MIN_SHRUNK_MAX_TOKENS, min(max_tokens, shrunk))


def _set_cooldown(provider: str, key_id: str, exc) -> None:
    """Writes cooldown_until:{provider}:{key_id} = a UTC unix timestamp
    to the bus after a PERMANENT_AUTH failure, so eo/panel.py's
    _best_match() can skip this specific account until that timestamp
    passes instead of only checking daily token usage (Fix B).
    Deliberately mirrors log_usage()'s own "never raises" contract below
    -- a cooldown-write failure should never take down the actual
    generate_text() call that triggered it, it just means this account
    isn't skipped early next time, same as if quota tracking itself had
    failed to log.

    Phase 3e: this now fires from exactly one call site per branch --
    the ErrorBucket.PERMANENT_AUTH arm below -- rather than
    unconditionally at the top of every `except _TRANSIENT_ERRORS` block.
    _retry_after_seconds(exc) resolves to the long (6h)
    _PERMANENT_ERROR_COOLDOWN_SECONDS duration for the 401/403 status
    codes that land in this bucket, so the actual duration written is
    unchanged -- only when it's written has narrowed. RATE_LIMIT_WINDOW
    failures with no headroom anywhere in the remaining chain get their
    own short, ledger-derived cooldown via _set_ledger_cooldown() below
    instead of this one; CONTEXT_LENGTH_EXCEEDED, MALFORMED_REQUEST, and
    TRANSIENT_NETWORK no longer write a cooldown at all -- none of those
    three indicate the account/key itself is bad or rate-limited, so
    cooling it down was never the correct signal for them.
    """
    try:
        cooldown_until = datetime.now(UTC).timestamp() + _retry_after_seconds(exc)
        bus_write(f"cooldown_until:{provider}:{key_id}", cooldown_until)
    except Exception as write_exc:
        print(f"  [llm_client] cooldown write failed (non-fatal): {write_exc}")


def _set_ledger_cooldown(provider: str, key_id: str, wait_seconds: float) -> None:
    """Phase 3e: the RATE_LIMIT_WINDOW counterpart to _set_cooldown()
    above. Used only from the "neither does anything else remaining in
    the chain" arm of the RATE_LIMIT_WINDOW branch -- i.e. exactly the
    case where _decide_ledger_action() already decided this call site is
    about to sleep wait_seconds and retry THIS step in place. Writing
    that same short, ledger-derived duration as a cooldown (rather than
    _set_cooldown()'s exception-derived _retry_after_seconds(exc), which
    for a rate-limit response is often either absent or a whole-window
    figure far longer than the ledger's own reset estimate) means any
    other caller/worker consulting cooldown_until:{provider}:{key_id} in
    the meantime -- e.g. eo/panel.py's _best_match() -- sees a duration
    consistent with what the ledger itself believes, instead of a
    mismatched or overly long one. Same "never raises" contract as
    _set_cooldown(): a write failure here must never take down the
    generate_text() call that's already decided to wait and retry.
    """
    try:
        cooldown_until = datetime.now(UTC).timestamp() + wait_seconds
        bus_write(f"cooldown_until:{provider}:{key_id}", cooldown_until)
    except Exception as write_exc:
        print(f"  [llm_client] ledger cooldown write failed (non-fatal): {write_exc}")


def _model_cooldown_id(key_id: str, model: str) -> str:
    """Audit fix 2026-09-25: rate-limit / zero-quota cooldowns are recorded per
    (key, MODEL). Groq's TPM and Gemini's quota are per model, so cooling down
    the whole key because gpt-oss-120b was busy would also (wrongly) skip
    qwen/gpt-oss-20b on the same key. 401/403 cooldowns stay key-wide."""
    return f"{key_id}::{model}"


def _is_cooling_down(provider: str, key_id: str, model: str = None) -> bool:
    """Reads cooldown_until:{provider}:{key_id} straight off the bus --
    the same key _set_cooldown() above writes on every transient/
    permanent-error failure, and the same key eo/panel.py's
    _is_cooling_down() already reads for the tag-driven worker pool.
    That pool checks it before picking an account; the hardcoded CHAIN
    walked by generate_text()/stream_completion() below never did, so a
    step whose key had already earned a 6-hour cooldown (e.g. a 403
    PERMISSION_DENIED -- see _PERMANENT_ERROR_STATUS_CODES above) was
    retried on every single call anyway, burning a real request (and
    the latency of waiting for it to fail) before falling through to
    the next step, every time, until the cooldown happened to be
    checked by some other code path.

    Fails toward "treat it as available" on a bad/missing read (no
    recorded cooldown, or a bus error) -- same posture
    eo/panel.py's own _is_cooling_down() takes, and the same "never let
    quota/cooldown bookkeeping take down the real call" contract
    _set_cooldown() itself follows above. A key genuinely still broken
    will just fail again and re-extend its own cooldown, so failing
    open here costs at most one wasted attempt, never a false skip of
    a key that's actually fine.
    """
    try:
        cooldown_until = bus_read(f"cooldown_until:{provider}:{key_id}", default=None)
        model_cooldown_until = (
            bus_read(f"cooldown_until:{provider}:{_model_cooldown_id(key_id, model)}", default=None)
            if model else None)
    except Exception:
        return False
    now_ts = datetime.now(UTC).timestamp()
    if cooldown_until and cooldown_until > now_ts:
        return True
    return bool(model_cooldown_until and model_cooldown_until > now_ts)


_client_cache = {}


def _get_groq(key_env: str, timeout: float = None) -> Groq:
    key = os.getenv(key_env)
    if not key:
        return None
    cache_key = ("groq", key_env, timeout)
    if cache_key not in _client_cache:
        kwargs = {"api_key": key}
        if timeout is not None:
            kwargs["timeout"] = timeout
        _client_cache[cache_key] = Groq(**kwargs)
    return _client_cache[cache_key]


def _get_mistral(key_env: str, timeout: float = None) -> OpenAI:
    key = os.getenv(key_env)
    if not key:
        return None
    cache_key = ("mistral", key_env, timeout)
    if cache_key not in _client_cache:
        kwargs = {"base_url": MISTRAL_BASE_URL, "api_key": key}
        if timeout is not None:
            kwargs["timeout"] = timeout
        _client_cache[cache_key] = OpenAI(**kwargs)
    return _client_cache[cache_key]


def _get_gemini(key_env: str, timeout: float = None) -> OpenAI:
    """Same OpenAI-SDK-via-base_url trick as _get_mistral() above --
    Gemini's OpenAI-compatibility layer takes a normal OpenAI
    client pointed at GEMINI_BASE_URL, so no new SDK dependency and no new
    branch in _call_step() (it's already provider-agnostic OpenAI-shaped)."""
    key = os.getenv(key_env)
    if not key:
        return None
    cache_key = ("gemini", key_env, timeout)
    if cache_key not in _client_cache:
        kwargs = {"base_url": GEMINI_BASE_URL, "api_key": key}
        if timeout is not None:
            kwargs["timeout"] = timeout
        _client_cache[cache_key] = OpenAI(**kwargs)
    return _client_cache[cache_key]


# PV-02: Anthropic's SDK refuses a non-streaming call whose max_tokens could
# take more than 10 minutes unless the client or the call sets an explicit
# timeout (anthropic/_base_client.py `_calculate_nonstreaming_timeout`, which
# only runs while the client still has the SDK's own default timeout). This
# module sizes max_tokens per call, so the client always gets an explicit
# timeout and that check can never fire. 180 s is a starting value for Haiku
# 5.5 replies of up to ~16K tokens; a step's own "timeout" overrides it.
_ANTHROPIC_DEFAULT_TIMEOUT_S = 180.0


def _get_anthropic(key_env: str, timeout: float = None) -> "Anthropic | None":
    """Native Anthropic client (PD-2). Unlike _get_groq()/_get_gemini() it
    reads the key through the model catalog (`api_key()`), the one reader of
    key variables from PV-01 on.

    max_retries=0 is REQUIRED: this module already retries (and rotates keys
    and steps); the SDK's own retries on top would multiply attempts and
    cost, and would hide 429s from the retry/cooldown logic that needs to
    see them. Returns None when the key is unset, like the other getters, so
    the chain walker skips the step."""
    key = _model_catalog.api_key(key_env)
    if not key:
        return None
    effective_timeout = timeout if timeout is not None else _ANTHROPIC_DEFAULT_TIMEOUT_S
    cache_key = ("anthropic", key_env, effective_timeout)
    if cache_key not in _client_cache:
        _client_cache[cache_key] = Anthropic(
            api_key=key, timeout=effective_timeout, max_retries=0)
    return _client_cache[cache_key]


def _get_huggingface(key_env: str, timeout: float = None) -> OpenAI:
    """Same trick again, pointed at HF's Inference Providers router. Note
    this is a genuinely different HF product surface than
    utils/embedding.py's embed_text() (which hits HF's older
    hf-inference/feature-extraction endpoint directly, not this router) --
    same HUGGINGFACE_API_KEY* token works for both, since it's just a
    Bearer credential on the account, but don't conflate the two call
    paths when debugging a failure in one vs. the other."""
    key = os.getenv(key_env)
    if not key:
        return None
    cache_key = ("huggingface", key_env, timeout)
    if cache_key not in _client_cache:
        kwargs = {"base_url": HF_ROUTER_BASE_URL, "api_key": key}
        if timeout is not None:
            kwargs["timeout"] = timeout
        _client_cache[cache_key] = OpenAI(**kwargs)
    return _client_cache[cache_key]


def _get_openrouter(key_env: str, timeout: float = None) -> OpenAI:
    """Same OpenAI-SDK-via-base_url trick as _get_mistral()/_get_gemini()/
    _get_huggingface() above -- OpenRouter's API is OpenAI-compatible, so no
    new SDK dependency and no new branch needed in the OpenAI-shaped half of
    _call_step(). Reasoning-suppression for this provider specifically is
    handled in _call_step() via extra_body, not here."""
    key = os.getenv(key_env)
    if not key:
        return None
    cache_key = ("openrouter", key_env, timeout)
    if cache_key not in _client_cache:
        kwargs = {"base_url": OPENROUTER_BASE_URL, "api_key": key}
        if timeout is not None:
            kwargs["timeout"] = timeout
        _client_cache[cache_key] = OpenAI(**kwargs)
    return _client_cache[cache_key]


def _get_cloudflare_creds(account_id_env: str, token_env: str):
    """Not a real client object (Cloudflare has no SDK client here, just
    a REST call) -- returns (account_id, token) or None if either is
    missing, so the calling code can skip this step the same way a
    missing key_env skips a step for the other three providers."""
    account_id = os.getenv(account_id_env)
    token = os.getenv(token_env)
    if not account_id or not token:
        return None
    return account_id, token


def _traced_generation(label: str, model: str, system_prompt: str, prompt_for_step: str,
                        agent_name: str, session_id: str, tier, path, domain):
    """D1 patch 2 -- returns a context manager yielding a Langfuse
    generation observation (or None if tracing is unavailable), never
    raising itself. Isolated as its own helper so both call sites below
    (cloudflare's REST path and the OpenAI-SDK-shaped path) share one
    place where a *tracing* failure is swallowed -- separately from the
    provider call itself, which must run exactly once either way. If
    this raises while building/entering the span, it's caught here and
    None is returned; the caller (see _end_traced_generation()'s `if
    traced is None: return` guard) then just runs the real LLM call
    untraced for this one step."""
    try:
        # D1 audit fix -- prompt_for_step/system_prompt were previously
        # attached to the span at full length (can be an entire generated
        # file for code-writer/scanner/report-writer roles). Truncated
        # here via truncate_for_trace() so a single span's contribution to
        # the export batch stays bounded; see eo/tracing.py's
        # TRACE_TEXT_CHAR_LIMIT docstring for why this is the fix that
        # matters most (batch *size*, not just the HTTP timeout).
        cm = get_tracer().start_as_current_observation(
            name=label, as_type="generation", model=model,
            input=truncate_for_trace(prompt_for_step),
            metadata={
                "system_prompt": truncate_for_trace(system_prompt), "agent_name": agent_name,
                "session_id": session_id, "tier": tier, "path": path,
                "domain": domain,
            },
        )
        gen = cm.__enter__()
        return (cm, gen)
    except Exception as trace_exc:
        _trace_logger.warning(
            "TRACE_EXPORT_FAILED: [%s] tracing failed to start for %s "
            "(non-fatal): %s", agent_name, label, trace_exc)
        return None


def _end_traced_generation(traced, agent_name: str, label: str, text, usage,
                            finish_reason, exc_info=(None, None, None)):
    """D1 patch 2 -- counterpart to _traced_generation(): records the
    result on the span (if tracing started) and closes it. `traced` is
    whatever _traced_generation() returned -- None, or an (cm, gen)
    pair. Any failure here (e.g. talking to Langfuse) is caught and
    logged, never propagated -- by this point the real provider call
    has already completed (or already failed on its own), so a
    tracing-side error here must not look like a failed/second LLM
    call to the rest of generate_text()."""
    if traced is None:
        return
    cm, gen = traced
    try:
        if exc_info[0] is None:
            # D1 audit fix -- same unbounded-payload issue as the input
            # side in _traced_generation() above: `text` is the full
            # completion, capped here for the same reason.
            gen.update(
                output=truncate_for_trace(text),
                usage_details=_usage_details_from_usage(usage),
                metadata={"finish_reason": finish_reason},
            )
        cm.__exit__(*exc_info)
    except Exception as trace_exc:
        _trace_logger.warning(
            "TRACE_EXPORT_FAILED: [%s] tracing failed to close for %s "
            "(non-fatal): %s", agent_name, label, trace_exc)


def _usage_details_from_usage(usage) -> dict | None:
    """D1 patch 2 -- same tolerant unwrap _log_usage() already does (SDK
    object with attributes, or cloudflare's plain dict, or None), reused
    here so Langfuse gets real prompt/completion/total numbers off the
    *same* usage object instead of a second, separately-computed guess.
    Returns None (not {}) when nothing usable is present, since passing
    an empty dict to usage_details would tell Langfuse "zero tokens"
    rather than "unknown" -- the cloudflare-often-absent case this
    module's own docstring already calls out."""
    if usage is None:
        return None

    def _get(key_attr, key_dict):
        val = getattr(usage, key_attr, None)
        if val is None and isinstance(usage, dict):
            val = usage.get(key_dict)
        return val

    prompt = _get("prompt_tokens", "prompt_tokens")
    completion = _get("completion_tokens", "completion_tokens")
    total = _get("total_tokens", "total_tokens")
    if prompt is None and completion is None and total is None:
        return None
    details = {}
    if prompt is not None:
        details["input"] = prompt
    if completion is not None:
        details["output"] = completion
    if total is not None:
        details["total"] = total
    return details


def _call_step(client, model: str, system_prompt: str, user_content: str,
                max_tokens: int = None, provider: str = None,
                reasoning_effort: str = None):
    """OpenAI-SDK-shaped call, used for groq/mistral/gemini/
    openrouter. Returns (text, usage, finish_reason) — usage is the
    provider SDK's usage object (has .total_tokens on all of them, since
    they're all OpenAI-compatible chat.completions responses) or None if
    the response didn't include one for some reason.

    OR-1c (reliability_overhaul_plan.md, empty-output guard): OpenRouter's
    free-tier auto-router ("openrouter/free") can land a call on a
    reasoning model. When that happens with a small max_tokens budget, the
    model spends the entire budget on hidden reasoning tokens and returns
    finish_reason == "length" with an EMPTY message.content -- confirmed
    live against openai/gpt-oss-120b:free (whole budget went to
    reasoning_tokens in the usage object, zero completion text). This is
    silent: no exception, no error field, just an empty string that looks
    like a normal (if unhelpful) response to any caller that doesn't
    specifically check for it.

    Fix here is two-part, gated on provider == "openrouter" so
    mistral/gemini call behavior is unchanged (provider == "groq" gets
    its own, separately-gated reasoning suppression -- see
    _GROQ_REASONING_EFFORT_BY_MODEL above -- since Groq's parameter
    shape/values differ from OpenRouter's `extra_body` one):
      1. Send `extra_body={"reasoning": {"exclude": true}}` so OpenRouter
         suppresses reasoning-token spend on models that support the
         param, leaving the full max_tokens budget for visible output.
      2. If the response still comes back with empty text AND
         finish_reason == "length" (some models on the free rotation may
         not honor `exclude`), raise _EmptyReasoningBudgetError so the
         caller (generate_text()) can retry with a larger budget instead
         of silently propagating an empty string downstream. Callers that
         call _call_step() directly (bypassing generate_text()) will see
         this exception rather than a swallowed empty string -- that's
         intentional; there's no safe default text to return here.

    Fix C (reliability guide, §3 "Fix C", truncation handoff):
    finish_reason is the third element of the tuple now — it's
    "length" when the provider stopped because it hit max_tokens
    (real, partial output exists and is worth keeping) versus "stop"
    for a normal completion. All three OpenAI-compatible providers
    here expose this on response.choices[0].finish_reason. Callers
    that don't care can just ignore the third value.

    Root Cause A fix: max_tokens is now an explicit argument instead
    of being omitted (which silently fell back to whatever short
    default the provider/SDK applies -- see the comment above
    _max_tokens_for()). generate_text() always resolves and passes a
    real value via _max_tokens_for(); callers hitting this function
    directly (there are none left as of this fix) still fall back to
    "don't send the key at all" when max_tokens is left None/falsy, so
    this stays backward compatible.

    Phase 3c: now returns a 4th element, `headers` -- the raw HTTP
    response headers (a case-insensitive mapping), so generate_text()
    can feed rate_ledger.record_headroom() the provider-reported
    x-ratelimit-* values (rule 1, the preferred signal -- see
    rate_ledger's module docstring) after every call. Getting at the
    headers means going through .with_raw_response.create(...) instead
    of .create(...) directly and parsing the body ourselves --
    confirmed present on both SDKs used here (groq,
    openai, the latter of which mistral/gemini/huggingface also ride via
    _get_mistral()/_get_gemini()/_get_huggingface()'s base_url trick).
    `headers` is best-effort like everything else in this tuple: a
    missing/empty mapping is a normal "this provider didn't send
    rate-limit headers on this call" outcome, not an error.

    OR-1: confirmed OpenRouter never sends x-ratelimit-* headers on any
    model tried, so `headers` will be an empty/near-empty mapping for
    every openrouter call, same as a provider that just didn't include
    them -- record_headroom() already treats that as a normal no-op, no
    special-casing needed here for that part."""
    # Bug fix (2026-08-28, injection-guard audit): the system message was
    # always included, even when system_prompt is "" (empty string is
    # still truthy-shaped here -- it was unconditionally appended as
    # {"role": "system", "content": ""}). That's fine for ordinary chat
    # models, but single-label classification models served behind this
    # same /chat/completions shape (e.g. Groq's llama-prompt-guard-2-86m,
    # see eo/injection_guard.py) reject any request that isn't exactly
    # one user message with a 400 ("messages must contains a single user
    # message for text classification models"). Every injection_guard
    # call was therefore malformed before it ever reached the model --
    # confirmed live, 100% failure rate -- and injection_guard.py's own
    # fail-open except-clause silently treated every one of those 400s
    # as "not flagged," so scraped web content was passing through
    # completely unscreened. Omitting the system message entirely when
    # it's empty/falsy fixes the 400 for classifier-shaped callers while
    # being a no-op for every existing chat-model caller, which always
    # passes a real system_prompt.
    messages = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": user_content})
    kwargs = dict(
        model=model,
        messages=messages,
    )
    if max_tokens:
        kwargs["max_tokens"] = max_tokens
    if provider == "openrouter":
        # Suppress reasoning-token spend -- see docstring above. Ignored
        # (harmlessly, per OpenRouter's docs) by models that don't expose
        # a reasoning budget at all.
        kwargs["extra_body"] = {"reasoning": {"exclude": True}}
    elif provider == "groq":
        # Bug fix (2026-09-13, SGA Groq-latency audit): mirror the
        # openrouter branch above for direct Groq calls -- see
        # _GROQ_REASONING_EFFORT_BY_MODEL's module-level comment for why
        # this is a per-model value rather than a single flag, and why
        # models absent from that map (llama-3.x/mistral/gemini shaped
        # calls never reach this branch anyway) are deliberately left
        # alone rather than guessing a value that would 400.
        _groq_reasoning_effort = _GROQ_REASONING_EFFORT_BY_MODEL.get(model)
        if _groq_reasoning_effort is not None:
            kwargs["reasoning_effort"] = _groq_reasoning_effort
            # include_reasoning=False just keeps the (still-generated,
            # for the gpt-oss family at "low") reasoning text out of the
            # response payload -- it does NOT reduce token spend on its
            # own, "reasoning_effort" above is what does that. Harmless
            # no-op for "none"-effort qwen calls, which never populate
            # the reasoning field to begin with.
            kwargs["include_reasoning"] = False
    # PV-08: an effort resolved from the run mode (step["effort"], see
    # _step_with_effort) replaces Groq's fixed "low" above and is sent to
    # Gemini; None (every step without "effort_class") changes nothing.
    kwargs.update(_openai_shaped_effort_kwargs(provider, model, reasoning_effort))
    raw_response = client.chat.completions.with_raw_response.create(**kwargs)
    headers = getattr(raw_response, "headers", None) or {}
    response = raw_response.parse()
    choice = response.choices[0]
    text = (choice.message.content or "").strip()
    usage = getattr(response, "usage", None)
    finish_reason = getattr(choice, "finish_reason", None)
    if provider == "openrouter" and not text and finish_reason == "length":
        raise _EmptyReasoningBudgetError(
            model=model, usage=usage, finish_reason=finish_reason,
        )
    return text, usage, finish_reason, headers


class _EmptyReasoningBudgetError(RuntimeError):
    """OR-1c: raised by _call_step() when an openrouter call comes back with
    empty message.content and finish_reason == "length" -- i.e. the whole
    max_tokens budget went to hidden reasoning tokens and nothing was left
    for visible output, even after requesting reasoning={"exclude": True}.
    generate_text() catches this specifically (see its dispatch wrapper) and
    retries the same step once with a larger max_tokens budget rather than
    letting an empty string propagate downstream as if it were a real,
    if unhelpful, response."""

    def __init__(self, model: str, usage, finish_reason: str):
        self.model = model
        self.usage = usage
        self.finish_reason = finish_reason
        reasoning_tokens = getattr(
            getattr(usage, "completion_tokens_details", None),
            "reasoning_tokens", None,
        )
        super().__init__(
            f"model '{model}' returned empty text with "
            f"finish_reason=length (reasoning_tokens={reasoning_tokens!r}, "
            f"full usage={usage!r}) -- entire max_tokens budget was likely "
            f"consumed by hidden reasoning; caller should retry with a "
            f"larger max_tokens"
        )


# --------------------------------------------------------------------------
# PV-02 -- native Anthropic step (claude-haiku-5-5), see the provider
# consolidation guide section 4.3. Nothing in any chain selects it yet.
#
# What Haiku 5.5 does NOT accept, so this path never sends it: temperature,
# top_p, top_k, and an assistant-message prefill (all are HTTP 400). Effort
# goes in output_config={"effort": ...}; thinking is adaptive and its blocks
# come back empty unless a summary is requested, so ONLY blocks whose type is
# "text" are read. Prompts over 100,000 tokens (cache reads and writes
# included) are billed at the higher rate for the whole request -- that is
# priced in PV-06, and routed away from in PV-10 (LONG_PROMPT_EST_TOKENS).
# --------------------------------------------------------------------------

_ANTHROPIC_EFFORTS = ("low", "medium", "high")
_ANTHROPIC_DEFAULT_EFFORT = "medium"  # until PV-08 sets step["effort"] from the run mode

# Extra output budget for hidden thinking: eo/model_catalog.py REASONING_HEADROOM,
# by abstract level (PV-08 made it one table for all three providers; STARTING
# GUESSES, PV-19 measures the real reasoning tokens and corrects them). Thinking
# tokens are billed as output and come out of max_tokens, so without this room a
# medium/high call can end with an empty text block. See _reasoning_headroom().

_ANTHROPIC_JSON_INSTRUCTION = "Respond with one JSON object and nothing else."

# Messages API stop_reason -> the finish_reason strings the rest of this
# module already understands (_handle_finish_reason() continues on "length").
_ANTHROPIC_STOP_REASON_MAP = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
    "tool_use": "tool_calls",
}
_anthropic_unknown_stop_reasons_logged: set = set()


def _anthropic_effort(step: "dict | None") -> str:
    """The effort for an Anthropic step: step["effort"] when it is one of
    low/medium/high (PV-08 puts it there), otherwise medium."""
    effort = (step or {}).get("effort")
    return effort if effort in _ANTHROPIC_EFFORTS else _ANTHROPIC_DEFAULT_EFFORT


# --------------------------------------------------------------------------
# PV-08 -- reasoning effort by run mode (guide 4.5).
#
# Per call, a chain step's "effort_class" ("light" / "standard" / "heavy"; a
# step built by eo/model_catalog.slot_chain() has one, a hardcoded chain does
# not and counts as "standard") and the run mode in force (eo/run_settings.py)
# pick a cell of the catalog's EFFORT_TABLE: an abstract level (min / low /
# medium / high). EFFORT_PARAM turns the level into the PROVIDER's own value:
# Groq gpt-oss `reasoning_effort`, Gemini `reasoning_effort` (its lowest is
# "minimal"), Anthropic `output_config={"effort": ...}`. Both are written onto a
# COPY of the step, as step["effort"] (the provider's value) and
# step["effort_level"] (the abstract level, which the headroom is keyed by), so
# everything downstream reads the step and never the mode.
#
# Only for the models the catalog knows (a model_key_for() hit): any other
# model, and any provider without an effort parameter, is left exactly as it
# was. An explicit valid step["effort"] wins over the table (an override for
# a caller or a test; nothing in the codebase sets one).
# --------------------------------------------------------------------------

_effort_logger = logging.getLogger("utils.llm_client.effort")


def _effort_applies(provider: str, model: str) -> bool:
    """True when a resolved effort is sent for this provider and model: every
    Anthropic and Gemini model, and Groq's gpt-oss family (qwen on Groq takes
    "none", not low/medium/high, and is left alone)."""
    if provider == "groq":
        return "gpt-oss" in (model or "")
    return provider in ("anthropic", "gemini")


def _resolve_step_effort(step: dict, provider: str, model: str, session_id) -> "tuple | None":
    """(provider value, abstract level, mode, effort class) for this step on
    this call, or None when the step is outside the scheme (see above). Never
    raises."""
    if not isinstance(step, dict) or not _effort_applies(provider, model):
        return None
    valid = _model_catalog.effort_values(provider)
    mode = _run_settings.mode_for(session_id)
    effort_class = step.get("effort_class")
    if effort_class not in _model_catalog.EFFORT_CLASSES:
        effort_class = "standard"          # a caller that built its own chain
    explicit = step.get("effort")
    if isinstance(explicit, str) and explicit in valid:
        level = step.get("effort_level")
        if level not in _model_catalog.EFFORT_LEVELS:
            level = _model_catalog.level_for_value(provider, explicit)
        return explicit, level, mode, effort_class
    model_key = _model_catalog.model_key_for(provider, model)
    if model_key is None:
        return None
    level = _model_catalog.effort_level(mode, effort_class)
    return _model_catalog.effort_value(level, model_key), level, mode, effort_class


def _step_with_effort(step: dict, session_id) -> dict:
    """`step`, or a shallow COPY of it with "effort" and "effort_level" set from
    the run mode. The caller's chain is never mutated: a chain list is shared
    and reused across calls, and the next call may run in another mode. Also
    the one place that logs and counts the effort a call used."""
    resolved = _resolve_step_effort(step, step.get("provider"), step.get("model"), session_id)
    if resolved is None:
        return step
    value, level, mode, effort_class = resolved
    _run_settings.count_call(mode, level)
    _effort_logger.debug("effort: mode=%s class=%s level=%s value=%s model=%s",
                         mode, effort_class, level, value, step.get("model"))
    if step.get("effort") == value and step.get("effort_level") == level:
        return step
    return {**step, "effort": value, "effort_level": level}


def _step_with_key_hint(step):
    """PV-10 interim, removed by PV-14 (the balancer picks the key then).

    eo.dynamic_chain.build_fallback_chain_excluding clears the `key_env` hint of
    a step whose key a sibling worker already uses ("any key of this pool"). The
    retry engine below still reads `step["key_env"]` to know which key to call,
    so a step without one gets the primary key of its pool
    (eo.model_catalog.step_key_hint). Returns the step itself when it already
    has a key or names no catalog pool (then the old behaviour is unchanged),
    otherwise a shallow copy: the caller's chain is never mutated.
    """
    if not isinstance(step, dict) or step.get("key_env") or step.get("provider") == "cloudflare":
        return step
    hint = _model_catalog.step_key_hint(step)
    return {**step, "key_env": hint} if hint else step


def _reasoning_headroom(provider: str, model: str, step: "dict | None") -> int:
    """Extra max_tokens for hidden reasoning on this step: REASONING_HEADROOM at
    the step's abstract level. 0 for a step that carries no effort, and for a
    provider/model that is sent none. Anthropic counts a step without an
    effort as the "medium" it is sent (PV-02)."""
    if not _effort_applies(provider, model):
        return 0
    step = step or {}
    value = _anthropic_effort(step) if provider == "anthropic" else step.get("effort")
    level = step.get("effort_level")
    if level not in _model_catalog.EFFORT_LEVELS:
        level = _model_catalog.level_for_value(provider, value)
    return _model_catalog.reasoning_headroom(level)


def _valid_step_effort(step: dict, provider: str) -> "str | None":
    """step["effort"] when it is a value `provider` accepts, else None. Read
    AFTER _step_with_effort(): the table's answer, an explicit valid value, or
    (for a step outside the scheme) nothing."""
    value = step.get("effort") if isinstance(step, dict) else None
    return value if isinstance(value, str) and value in _model_catalog.effort_values(provider) else None


def _openai_shaped_effort_kwargs(provider: str, model: str, effort: "str | None") -> dict:
    """chat.completions.create() kwargs that carry a resolved effort to an
    OpenAI-shaped provider: Groq's gpt-oss family (reasoning_effort, with the
    reasoning text kept out of the payload, as _call_step() always did) and
    Gemini's OpenAI-compatible endpoint (reasoning_effort). {} for no effort
    and for every other provider/model, so those calls are unchanged."""
    if not effort:
        return {}
    if provider == "groq" and "gpt-oss" in (model or ""):
        return {"reasoning_effort": effort, "include_reasoning": False}
    if provider == "gemini":
        return {"reasoning_effort": effort}
    return {}


def _catalog_max_output_tokens(provider: str, model: str) -> "int | None":
    """The catalog's max_output_tokens for a provider/model id, or None for
    a model the catalog does not know."""
    for spec in _model_catalog.MODELS.values():
        if spec["provider"] == provider and spec["id"] == model:
            return spec["max_output_tokens"]
    return None


class _AnthropicUsage:
    """Anthropic's usage object re-shaped like the OpenAI-compatible one every
    consumer in this module (and eo/usage_ledger, eo/credits) already reads.

    Anthropic reports cache reads and writes SEPARATELY from input_tokens, so
    prompt_tokens here is the TOTAL prompt (input + cache writes + cache
    reads) and the cache-read part is exposed as
    prompt_tokens_details.cached_tokens -- exactly the adaptation eo/credits.py
    documents. The total also drives Haiku's 100,000-token billing threshold.
    Thinking tokens are already inside output_tokens; they are surfaced as
    completion_tokens_details.reasoning_tokens for the [TIMING] diagnostic."""

    def __init__(self, usage):
        def _n(name):
            value = getattr(usage, name, None)
            return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0

        self.input_tokens = _n("input_tokens")
        self.cache_creation_input_tokens = _n("cache_creation_input_tokens")
        self.cache_read_input_tokens = _n("cache_read_input_tokens")
        self.output_tokens = _n("output_tokens")
        self.prompt_tokens = (self.input_tokens + self.cache_creation_input_tokens
                              + self.cache_read_input_tokens)
        self.completion_tokens = self.output_tokens
        self.total_tokens = self.prompt_tokens + self.completion_tokens
        self.prompt_tokens_details = type(
            "PromptTokensDetails", (), {"cached_tokens": self.cache_read_input_tokens})()
        details = getattr(usage, "output_tokens_details", None)
        thinking = getattr(details, "thinking_tokens", None) if details is not None else None
        self.completion_tokens_details = type(
            "CompletionTokensDetails", (),
            {"reasoning_tokens": thinking if isinstance(thinking, int) else None})()

    def __repr__(self):
        return (f"_AnthropicUsage(prompt={self.prompt_tokens}, "
                f"cache_read={self.cache_read_input_tokens}, "
                f"output={self.completion_tokens})")


def _anthropic_text(message) -> str:
    """Concatenated text of the content blocks whose type is "text". Thinking
    (and every other block type) is ignored."""
    parts = []
    for block in getattr(message, "content", None) or []:
        if getattr(block, "type", None) == "text":
            parts.append(getattr(block, "text", "") or "")
    return "".join(parts).strip()


def _anthropic_finish_reason(stop_reason) -> str:
    """Maps stop_reason to this module's finish_reason vocabulary. Anything
    unrecognised (refusal, pause_turn, model_context_window_exceeded, ...)
    becomes "stop" and is logged once per reason."""
    mapped = _ANTHROPIC_STOP_REASON_MAP.get(stop_reason)
    if mapped is not None:
        return mapped
    if stop_reason not in _anthropic_unknown_stop_reasons_logged:
        _anthropic_unknown_stop_reasons_logged.add(stop_reason)
        print(f"  [llm_client] anthropic stop_reason {stop_reason!r} has no mapping; "
              f"treating it as 'stop' (logged once per reason).")
    return "stop"


def _anthropic_request_kwargs(model: str, system_prompt: str, user_content: str,
                              max_tokens, effort: str, json_mode: bool) -> dict:
    """The one place the Messages API request is built, shared by the
    blocking and streaming paths. Deliberately has NO temperature, top_p,
    top_k or assistant prefill (Haiku 5.5 rejects them) and no `thinking`
    parameter (adaptive is the default)."""
    system = system_prompt or ""
    if json_mode:
        system = f"{system}\n\n{_ANTHROPIC_JSON_INSTRUCTION}" if system else _ANTHROPIC_JSON_INSTRUCTION
    kwargs = {
        "model": model,
        "max_tokens": max_tokens or DEFAULT_MAX_TOKENS,
        "messages": [{"role": "user", "content": user_content}],
        "output_config": {"effort": effort if effort in _ANTHROPIC_EFFORTS
                          else _ANTHROPIC_DEFAULT_EFFORT},
    }
    if system:
        kwargs["system"] = system
    return kwargs


def _call_anthropic_step(client, model: str, system_prompt: str, user_content: str,
                         max_tokens: int = None, effort: str = _ANTHROPIC_DEFAULT_EFFORT,
                         json_mode: bool = False):
    """Blocking native-Anthropic call. Returns the same 4-tuple every step
    function returns, (text, usage, finish_reason, headroom_headers); the
    last element is always None (rate limits are the balancer's job from
    PV-14 on, not response headers').

    A reply with no text and finish_reason "length" means thinking used the
    whole budget; it raises _EmptyReasoningBudgetError so the dispatch
    closure in _walk_chain_once() retries once with a larger budget instead
    of returning an empty string as if it were an answer."""
    kwargs = _anthropic_request_kwargs(model, system_prompt, user_content,
                                       max_tokens, effort, json_mode)
    message = client.messages.create(**kwargs)
    text = _anthropic_text(message)
    usage = _AnthropicUsage(getattr(message, "usage", None))
    finish_reason = _anthropic_finish_reason(getattr(message, "stop_reason", None))
    if not text and finish_reason == "length":
        raise _EmptyReasoningBudgetError(model=model, usage=usage, finish_reason=finish_reason)
    return text, usage, finish_reason, None


def _stream_anthropic_step(client, model: str, system_prompt: str, user_content: str,
                           max_tokens, effort: str, json_mode: bool, on_text):
    """Streaming twin of _call_anthropic_step(): calls on_text(delta) for each
    text delta and returns (usage, finish_reason) once the stream ends. Uses
    messages.stream() as a context manager, so the HTTP stream is closed on
    every exit including an exception or a cancelled run."""
    kwargs = _anthropic_request_kwargs(model, system_prompt, user_content,
                                       max_tokens, effort, json_mode)
    with client.messages.stream(**kwargs) as stream:
        for delta in stream.text_stream:
            if delta:
                on_text(delta)
        final = stream.get_final_message()
    return (_AnthropicUsage(getattr(final, "usage", None)),
            _anthropic_finish_reason(getattr(final, "stop_reason", None)))


# --------------------------------------------------------------------------
# Phase 2 step 2.5 — real (non-test-harness) tool-calling classification.
#
# scripts/test_tool_calling.py (steps 2.3/2.4) proved out a system prompt +
# tools array against Groq's openai/gpt-oss-120b specifically (migrated
# off llama-3.3-70b-versatile, which Groq has decommissioned), and talks
# to Groq directly via the `openai` SDK, deliberately bypassing this
# module's whole fallback chain (see that script's own header comment).
#
# generate_text()/_call_step()/_call_cloudflare_step() above still don't
# accept a `tools` kwarg at all -- that's the two gaps flagged in this
# module's own docstring (step 2.1 findings), and wiring `tools` through
# the *entire* multi-provider chain (including Cloudflare's raw REST
# shape) is real, separate work, not required by step 2.5's actual scope:
# "add the classification call before sendTask() -- but only log the
# result for now, don't branch." So this function deliberately mirrors
# the test harness's choice rather than solving those two gaps: single
# provider (Groq, the one step 2.1/2.4 actually validated), no fallback
# chain, no retries beyond what's needed to not crash on a flaky call.
#
# This function is written to NEVER raise. A classification-only,
# log-only feature must not be able to break (or even slow down) the
# real send path if GROQ_API_KEY is unset, Groq is down, or the model
# emits something unparseable -- any of those just means "no
# classification this turn," not a failed message send. Callers get back
# a dict with an "error" key instead of an exception.
# --------------------------------------------------------------------------

# llama-3.3-70b-versatile decommissioned by Groq; this single-model, no-
# fallback path (see block comment above) doesn't have room for a second
# model, so openai/gpt-oss-120b was picked as the closer capability match
# of the two suggested replacements -- qwen/qwen3.6-27b is used elsewhere.
CLASSIFY_INTENT_MODEL = "openai/gpt-oss-120b"
CLASSIFY_INTENT_KEY_ENV = "GROQ_API_KEY"  # shared default key, same as most chains above


# CHANGED — Phase 2 step 2.4 revisit, surfaced by Phase 5 step 5.8's
# fuller coverage run (scripts/test_capability_coverage.py). The
# original prompt's closing line -- "if a request could reasonably map
# to more than one tool, don't call any of them" -- turned out to be
# read by the model far more broadly than intended: it started treating
# *the mere existence of other, differently-shaped tools* as grounds to
# hedge, not just genuinely open-ended requests. Confirmed misfires
# (5.8's run, all 3/3 repeats, well-tuned model just refusing to
# commit): "Quiz me on what I just read." / "Can you test me on this
# material?" (both -> no call, expected generate_study_quiz), "Give me
# a summary I can study from." / "I need a written summary to study
# from." (both -> no call, expected generate_study_guide), "Map out the
# connections between these topics." (-> no call, expected
# generate_mindmap, model asked "mind map or clusters?"), "What should
# I be taking notes on here?" (-> no call, expected
# generate_suggested_notes), and (new in 5.8) "Give me a video
# walkthrough of this material." (-> no call, expected
# generate_video_overview). In every one of these the user named a
# specific kind of material clearly enough for a human to act on
# without asking -- the old prompt's "more than one tool could apply"
# framing was true only in the trivial sense that *some* tool always
# exists that isn't the right one, not that this request was actually
# unclear between two candidates.
#
# Fix: replace the blanket "hedge if >1 tool could apply" rule with (a)
# a few concrete examples of confident classification despite wording
# that doesn't echo the tool's own name, and (b) an explicit statement
# that other tools merely existing isn't itself a reason to hedge --
# only genuine open-endedness about *which* material the user wants
# (e.g. "what should I do next", "help me study this") should trigger a
# clarifying question instead of a call. The individual tool
# descriptions (api/server.py's CAPABILITIES_MANIFEST) were tightened
# alongside this same fix to spell out the confusable-neighbor
# distinctions this prompt's examples reference (study_guide vs
# mindmap vs facts, mindmap vs clusters, video_overview's "walkthrough"
# synonym) -- prompt and descriptions were tuned together against the
# same 5.8 test cases, not independently.
CLASSIFY_INTENT_SYSTEM_PROMPT = (
    "You are the assistant for a study workspace app. You have tools "
    "that generate study materials from the sources currently in the "
    "user's workspace.\n\n"
    "Call a tool whenever the user's request clearly names or "
    "describes one of these materials -- even if their wording doesn't "
    "echo the tool's own name. For example: 'quiz me', 'test my "
    "understanding', and 'test me on this material' should all call "
    "generate_study_quiz; 'a summary I can study from' and 'a written "
    "summary' should both call generate_study_guide; 'map out how "
    "these connect' and 'show me how these relate' should call "
    "generate_mindmap; 'what should I take notes on' should call "
    "generate_suggested_notes; 'a video walkthrough' or 'an explainer "
    "video' should call generate_video_overview. The fact that *other*, "
    "differently-shaped tools also exist is not itself a reason to "
    "hedge or ask a clarifying question -- only do that when the "
    "request itself is genuinely open-ended about which kind of "
    "material the user wants (e.g. 'what should I do next', 'help me "
    "study this'), not merely because more than one tool happens to be "
    "available.\n\n"
    "Watch out for near-misses that sound like a tool but aren't: 'a "
    "step-by-step study workflow' or 'a good study plan' for a topic "
    "asks for an ordered sequence of steps, NOT a written summary -- "
    "don't call generate_study_guide for these, and don't call any "
    "other tool either, since none of them cover ordered study plans "
    "yet. Being willing to commit to a clear match (above) doesn't mean "
    "reaching for the closest-sounding tool when the request is asking "
    "for something structurally different from anything on offer.\n\n"
    "If the request doesn't match any tool -- including requests for "
    "things that sound similar but aren't offered, small talk, or "
    "anything unrelated to the workspace -- do NOT call a tool. Just "
    "reply normally in plain text: say what you can help with instead, "
    "or ask a clarifying question.\n\n"
    "Call at most one tool per turn."
)


def classify_tool_intent(message: str, tools: list) -> dict:
    """
    Sends `message` (a single chat turn) plus `tools` (built by
    utils.capability_tools.manifest_to_tools() from the Phase 1
    capability manifest) to Groq with tool_choice="auto", and returns a
    normalized classification result:

        {"tool_calls": [{"name": str, "arguments": dict}, ...],
         "ambiguous": bool,   # >1 simultaneous tool call -- ignore names, treat as no match
         "content": str | None,   # the model's plain-text reply, if it didn't call a tool
         "error": str | None}     # set (and the other fields empty/None) on any failure

    Nothing here calls generateNotebooks(...) or any other side-effecting
    endpoint -- step 2.5 is log-only by design. Branching on this result
    (the "high-confidence tool call" dispatch) is step 2.6.

    If `tools` is empty (e.g. every capability happens to be disabled),
    returns immediately without making a call -- there's nothing for the
    model to classify against.
    """
    if not tools:
        return {"tool_calls": [], "ambiguous": False, "content": None, "error": "no tools available"}

    client = _get_groq(CLASSIFY_INTENT_KEY_ENV)
    if client is None:
        return {"tool_calls": [], "ambiguous": False, "content": None,
                 "error": f"{CLASSIFY_INTENT_KEY_ENV} not set"}

    try:
        response = client.chat.completions.create(
            model=CLASSIFY_INTENT_MODEL,
            messages=[
                {"role": "system", "content": CLASSIFY_INTENT_SYSTEM_PROMPT},
                {"role": "user", "content": message},
            ],
            tools=tools,
            tool_choice="auto",
        )
    except Exception as exc:  # fail open, see header comment -- any failure just means "no classification this turn"
        return {"tool_calls": [], "ambiguous": False, "content": None, "error": str(exc)}

    choice = response.choices[0].message
    raw_tool_calls = choice.tool_calls or []

    if not raw_tool_calls:
        return {"tool_calls": [], "ambiguous": False, "content": (choice.content or None), "error": None}

    if len(raw_tool_calls) > 1:
        # Multiple simultaneous calls = low-confidence classification.
        # Step 2.6's dispatch should treat this the same as "no tool
        # call" and fall through to sendTask(), not execute all of them.
        return {"tool_calls": [], "ambiguous": True, "content": None, "error": None}

    call = raw_tool_calls[0]
    raw_args = call.function.arguments
    try:
        # Empty-properties schemas ("whole" scope) can come back as the
        # literal string "null" rather than "{}" (the known null-args
        # quirk from step 2.4's findings) -- normalize so callers get a
        # plain dict either way.
        args = json.loads(raw_args) if raw_args and raw_args != "null" else {}
        if args is None:
            args = {}
    except json.JSONDecodeError:
        args = {"_unparsed": raw_args}

    return {
        "tool_calls": [{"name": call.function.name, "arguments": args}],
        "ambiguous": False,
        "content": None,
        "error": None,
    }


def _call_cloudflare_step(creds, model: str, system_prompt: str, user_content: str,
                           json_mode: bool = False, max_tokens: int = None):
    """Plain REST call — Cloudflare Workers AI has no OpenAI-compatible
    SDK, so this is its own path rather than going through _call_step().
    Returns (text, usage_dict_or_None). See the module docstring's
    CLOUDFLARE CAVEAT: usage is frequently absent from this response.

    json_mode: when True, sends response_format: {"type": "json_object"}
    -- only reliable on models Cloudflare has confirmed for JSON Mode
    (see dependency_mapper.py's docstring for why it opts into this).
    Default False keeps every existing caller (reviewer.py, fixer_pool.py,
    security_scanner.py's Cloudflare fallback steps) byte-for-byte
    unchanged -- they never set this key in their chain, so this param
    stays at its default for them.

    Root Cause A fix: max_tokens is threaded through to Workers AI's
    own "max_tokens" request field the same way _call_step() now
    threads it to the OpenAI-compatible providers -- previously this
    request never set it either, riding on Cloudflare's own default.

    Phase 3c: now returns a 4th element, `headers` -- the raw REST
    response's headers (a `requests` CaseInsensitiveDict), mirroring
    _call_step()'s new 4th return value so generate_text() can feed
    both branches into rate_ledger.record_headroom() the same way. Per
    the module docstring's CLOUDFLARE CAVEAT above (usage is often
    absent from this response entirely), don't assume Cloudflare's
    headers carry standard x-ratelimit-* fields either -- Workers AI
    isn't confirmed to send them. This is threaded through anyway (a)
    on the chance a given account/model does surface them, matching the
    same honest-but-hopeful posture the usage field already gets, and
    (b) so the cloudflare branch in generate_text() doesn't need a
    special-cased call shape vs. the SDK branch. record_headroom()
    itself already treats an all-None reading as a no-op (see its own
    docstring), so a Cloudflare call with no rate-limit headers costs
    nothing beyond one harmless bus write of empty values."""
    account_id, token = creds
    url = f"https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/{model}"
    payload = {
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ],
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    if max_tokens:
        payload["max_tokens"] = max_tokens
    try:
        response = requests.post(
            url,
            headers={"Authorization": f"Bearer {token}"},
            json=payload,
            timeout=60,
        )
        response.raise_for_status()
    except requests.exceptions.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else None
        if status == 429 or (status is not None and 500 <= status < 600):
            raise _CloudflareTransientError(str(exc)) from exc
        raise  # auth errors, 4xx other than 429 -- a real bug, don't mask it
    except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
        raise _CloudflareTransientError(str(exc)) from exc

    data = response.json()
    if not data.get("success", True) and data.get("errors"):
        # Cloudflare can return HTTP 200 with an error payload inside --
        # treat as transient (matches reviewer.py/fixer_pool.py/
        # security_scanner.py's existing hand-rolled behavior for this).
        raise _CloudflareTransientError(f"Cloudflare error: {data['errors']}")

    result = data.get("result", {}) or {}
    text = (result.get("response", "") or "")
    # Some structured/tool-shaped completions (seen on
    # @cf/meta/llama-3.1-8b-instruct, wired into eo/panel.py's
    # MEMBER_B_CHAIN) come back with result["response"] as a nested
    # dict/list instead of a plain string. A non-empty dict/list is
    # truthy, so the `or ""` above doesn't rescue it, and the old
    # `text.strip()` below threw AttributeError on the un-stringified
    # object -- which isn't in _TRANSIENT_ERRORS, so it wasn't caught
    # chain-locally and killed the whole member vote instead of just
    # this step. Normalize to a string here so callers always get text.
    if not isinstance(text, str):
        text = json.dumps(text) if text else ""
    usage = result.get("usage")  # often absent -- see module docstring
    # Fix C: Cloudflare Workers AI's REST response doesn't expose a
    # finish_reason field the way the OpenAI-compatible providers do, so
    # this is almost always None. Kept as a real lookup (not a hardcoded
    # None) in case a given model/account does surface it, but don't
    # rely on Cloudflare ever reporting "length" -- truncation handoff
    # (below) simply won't trigger for a Cloudflare step in practice,
    # same honest-scoping caveat as the module docstring's usage-object
    # caveat above.
    finish_reason = result.get("finish_reason")
    return text.strip(), usage, finish_reason, response.headers


# Perf audit follow-up (latency discussion, point #5): the per-session
# ledger_events:{session_id} counter below answers "how did THIS run
# behave," which is what api/task_runner.py's per-task quota_summary
# needs -- but it can't answer the standing aggregate question the
# discussion raised: in practice, does generate_text() mostly reroute
# to another provider immediately, or does it mostly sleep-and-retry
# the same one in place? Answering that by walking every session_id's
# own short-TTL'd (1h) key would mean already having a durable list of
# every session_id that ever ran, which nothing keeps. Instead, this is
# a second, GLOBAL, non-session-scoped tally -- same shape as
# eo/chat_page_cache.py's _STATS_HIT_KEY/_STATS_MISS_KEY: one incr()
# per event, a 30-day rolling TTL (refreshed only on each key's first
# increment in a cycle, per incr()'s own docstring), read back by
# get_ledger_event_stats() below.
_LEDGER_EVENT_STATS_TTL_SECONDS = 60 * 60 * 24 * 30  # 30 days -- matches
# chat_page_cache.py's STATS_TTL_SECONDS: long enough for a meaningful
# sample, not infinite.


def _ledger_event_stats_key(kind: str) -> str:
    return f"ledger_events_global:{kind}"


def _record_ledger_event(session_id: str, kind: str) -> None:
    """Phase 8c -- best-effort per-task counter of how the ledger's
    gating actually behaved during this run, read back at the end of
    api/task_runner.py's run_task() via
    eo/quota_sentinel.get_ledger_event_counts(). `kind` is one of:
      "wait"             -- _run_chain_step() slept and retried the
                             same step in place (_ledger_gate()
                             returned "waited-retry").
      "reroute"          -- a step was skipped in favor of a later
                             step with headroom (_ledger_gate()
                             returned "reroute").
      "provider_failure" -- a call actually went out and came back
                             with a transient provider error (rate
                             limit/5xx/timeout) -- a genuine failure,
                             not a ledger gating decision, and the
                             thing the per-task summary needs to
                             distinguish from the two above.

    Session-scoped and short-TTL'd (1h -- generously longer than any
    single task run) since this is a per-task-run signal, not a
    durable metric like usage:{provider}:{key_id}:{date} above; no
    caller reads it past the run it was recorded for. Same non-atomic
    read-modify-write as log_usage()'s own counter above -- a lost
    increment under concurrent same-session calls (a fan-out group)
    undercounts a best-effort dashboard figure by at most a handful,
    not something worth a distributed lock for. Never raises -- an
    accounting miss here must never take down the actual call it's
    counting.

    Perf audit follow-up (#5): also bumps the GLOBAL counter above
    (see _ledger_event_stats_key()), in its own separate try/except so
    a hiccup writing the dashboard aggregate can never affect, or get
    blamed for a failure in, the per-session accounting the real
    per-task quota_summary depends on. That bump happens BEFORE the
    session_id check below and doesn't require one -- unlike the
    per-session write, the global tally isn't attributing to any one
    run, so it still counts non-HTTP callers (e.g. eo/loop_v4.py's CLI
    `main()` path) that may never have minted a real session_id."""
    if kind not in ("wait", "reroute", "provider_failure"):
        return
    try:
        bus_incr(_ledger_event_stats_key(kind), ex=_LEDGER_EVENT_STATS_TTL_SECONDS)
    except Exception as exc:
        print(f"  [llm_client] _record_ledger_event global counter failed (non-fatal): {exc}")
    if not session_id:
        return
    try:
        db_key = f"ledger_events:{session_id}"
        current = bus_read(db_key, default={"wait": 0, "reroute": 0, "provider_failure": 0})
        current[kind] = current.get(kind, 0) + 1
        bus_write(db_key, current, ex=3600)
    except Exception as exc:
        print(f"  [llm_client] _record_ledger_event failed (non-fatal): {exc}")


def get_ledger_event_stats() -> dict:
    """Perf audit follow-up (#5): the GLOBAL counterpart to
    eo/quota_sentinel.get_ledger_event_counts()'s per-session view --
    see _record_ledger_event()'s own docstring for why a second,
    non-session-scoped counter exists.

    Returns {"wait": int, "reroute": int, "provider_failure": int,
    "reroute_rate": float | None}. reroute_rate is computed over
    wait+reroute only (deliberately excluding provider_failure, which
    answers a different question -- "did a call that went out fail" --
    from "did the ledger avoid waiting before the call went out"), and
    is None rather than 0.0 with no data yet, same "don't confuse cold
    with zero" convention eo/chat_page_cache.get_cache_stats()'s own
    hit_rate already uses.

    This is the number the latency discussion's point #5 asks for:
    a high reroute_rate confirms generate_text() already treats
    "another provider has headroom" as the common case, not
    "sleep and retry the same one" -- check here before touching any
    of _handle_transient_error()'s retry-vs-reroute branches."""
    wait = bus_read(_ledger_event_stats_key("wait"), default=0) or 0
    reroute = bus_read(_ledger_event_stats_key("reroute"), default=0) or 0
    provider_failure = bus_read(_ledger_event_stats_key("provider_failure"), default=0) or 0
    gating_total = wait + reroute
    return {
        "wait": wait,
        "reroute": reroute,
        "provider_failure": provider_failure,
        "reroute_rate": (reroute / gating_total) if gating_total else None,
    }


# Bug fix (audit follow-up): usage:{provider}:{key_id}:{date} (and the
# same-shaped usage_by_domain:*/usage_by_workspace:* keys below) is a
# per-CALENDAR-DAY record -- there is never a legitimate reason for one
# to live past the day or two after the date embedded in its own key
# name. Before this fix these writes had no TTL at all, so a bad value
# ever written under this key -- e.g. the pre-Migration-Part-8 tracking
# system's incompatible "a flat, never-date-scoped usage:{key_env}
# counter" shape (see eo/quota_sentinel.py's own module docstring) --
# would sit there forever and get read by every later day's log_usage()
# call under a DIFFERENT date-scoped key today, sure, but any other
# non-dict value written by any future bug would have the exact same
# unbounded lifetime. A short TTL makes any such corruption self-heal
# within a couple of days instead of persisting indefinitely.
_USAGE_RECORD_TTL_SECONDS = 2 * 24 * 60 * 60  # 2 days -- one full day of
# slack past the date in the key itself, so a read issued right at a UTC
# day boundary never sees the key vanish out from under it mid-request.


def _read_usage_record(key: str) -> dict:
    """Bug fix (audit follow-up): bus_read() returns exactly whatever was
    JSON-decoded from Redis, with no shape guarantee -- log_usage() below
    (and its domain/workspace siblings) immediately does
    `current.get("requests", 0) + 1` on that result, which raises
    AttributeError: 'str' object has no attribute 'get' the moment
    anything other than a dict is stored at this key (silently caught by
    log_usage()'s own try/except as a "non-fatal" usage-logging failure
    -- meaning it fails exactly when you're already trying to understand
    quota pressure). Centralizing the read here, instead of three
    separate `bus_read(key, default={...})` call sites each trusting the
    stored shape, means every one of them gets the same defensive
    isinstance check for free and can never drift out of sync again."""
    record = bus_read(key, default=None)
    if not isinstance(record, dict):
        return {"requests": 0, "tokens": 0}
    return record


def log_usage(provider: str, key_id: str, tokens, session_id: str = None, tier=None,
              path: str = None, agent_name: str = "Agent", domain: str = None,
              model: str = None) -> None:
    """Public usage logger -- increments today's usage:{provider}:{key_id}:{date}
    entry in Upstash and fires a usage_update event. Never raises.

    Quota-reality fix, §1: `model` (optional) is stored on the daily
    record as `record["model"]` -- the actual model string this call
    used, so get_quota_snapshot() can look up QUOTA_CONFIG[provider][model]
    instead of guessing which model an account is on. Overwrites the
    previous value on each call (a key_id can call more than one model in
    a day -- e.g. performance_reviewer.py's two-model chain on one
    Gemini key -- so this reflects the most recent call, not a running
    history; see eo/quota_sentinel.py's _model_for() for the fallback
    used before any call has landed today).

    Unlike the old behavior (see _log_usage below), this ALWAYS logs the
    request when called, even if `tokens` is None -- only the token count
    is skipped in that case. This is what the module's own CLOUDFLARE
    CAVEAT comment already promised ("request counts may be the more
    reliable Cloudflare signal for now") but the previous implementation
    didn't actually deliver: it silently logged nothing at all, not even
    a request count, whenever a usage object was missing.

    Call this directly for any provider call that doesn't go through
    generate_text() -- e.g. duplication_checker.py's / memory_search.py's
    HuggingFace embedding calls, which have no chat-completion "usage"
    object to extract a token count from at all.

    Migration Part 27 §1: `path` (str) added alongside the original
    `tier` (int) param, rather than replacing it. These are genuinely two
    different callers, not one migrated name: eo/executor.py's
    boundary-A agents (code_writers, reviewer, fixer_pool,
    security_scanner, the *_lean trio) were migrated to the string
    `path` label ("instant"/"direct"/"fixed"/"adaptive") and are the ones
    that were crashing here with `path=` unexpected-keyword errors.
    dependency_mapper/documentation_agent/duplication_checker/
    memory_search's own `tier` (int) parameter was deliberately NOT part
    of that migration (see eo/executor.py's UNSCOPED_TIER_AGENTS comment)
    -- they still call this with `tier=`, and that keeps working
    unchanged. Both are accepted; the usage_update payload below includes
    whichever one the caller actually passed.

    Migration Part 2 §2.6 -- the one real cost-tracking gap the upgrade
    plan flagged: "per project or per section" breakdown. Two additions,
    both purely additive, neither changes the existing
    usage:{provider}:{key_id}:{date} key or its write path above:

    - `domain` (optional, e.g. "coding"/"simulate" -- eo/executor.py's
      dispatch already has this as decision.get("domain")) is written to
      a second key, usage_by_domain:{domain}:{date}, when given.
    - workspace_id is NOT a parameter here -- it's derived automatically
      from session_id via eo.chat_workspace.workspace_for_chat(), so no
      existing call site (there are ~20 of them across agents/*.py) needs
      to be touched to pass it explicitly. Written to
      usage_by_workspace:{workspace_id}:{date} when session_id resolves
      to a workspace.

    Both secondary writes are best-effort and silently skipped (not
    logged as an error) when domain/workspace_id isn't available for
    this call -- a call with neither still logs its request/token count
    to the account-level key exactly as before, it's simply not
    attributable to a project/section breakdown. See
    eo.quota_sentinel.get_usage_history_scoped() for the read side."""
    try:
        today = date.today().isoformat()
        db_key = f"usage:{provider}:{key_id}:{today}"
        current = _read_usage_record(db_key)
        current["requests"] = current.get("requests", 0) + 1
        if tokens is not None:
            current["tokens"] = current.get("tokens", 0) + tokens
        if model is not None:
            current["model"] = model
        bus_write(db_key, current, ex=_USAGE_RECORD_TTL_SECONDS)

        workspace_id = None
        if session_id:
            try:
                from eo.chat_workspace import workspace_for_chat
                ws = workspace_for_chat(session_id)
                workspace_id = ws["id"] if ws else None
            except Exception:
                workspace_id = None  # non-fatal: chat_workspace unavailable or session unresolved

        if domain:
            dom_key = f"usage_by_domain:{domain}:{today}"
            dom_current = _read_usage_record(dom_key)
            dom_current["requests"] = dom_current.get("requests", 0) + 1
            if tokens is not None:
                dom_current["tokens"] = dom_current.get("tokens", 0) + tokens
            bus_write(dom_key, dom_current, ex=_USAGE_RECORD_TTL_SECONDS)

        if workspace_id:
            ws_key = f"usage_by_workspace:{workspace_id}:{today}"
            ws_current = _read_usage_record(ws_key)
            ws_current["requests"] = ws_current.get("requests", 0) + 1
            if tokens is not None:
                ws_current["tokens"] = ws_current.get("tokens", 0) + tokens
            bus_write(ws_key, ws_current, ex=_USAGE_RECORD_TTL_SECONDS)

        emit_event(
            "usage_update",
            session_id=session_id,
            agent=agent_name,
            payload={
                "provider": provider,
                "key_id": key_id,
                "tokens_used_today": current["tokens"],
                # FIX (quota-reality, §1): QUOTA_CONFIG is now per-model, not
                # a flat per-provider number -- QUOTA_CONFIG.get(provider)
                # alone would return a dict here, not an int, and silently
                # break every consumer doing arithmetic on it (see
                # TokenUsageTab.jsx's live-session panel). Resolve via the
                # model this call actually used; None when it isn't known
                # or that model has no verified daily figure (e.g. mistral).
                # NOTE: this field is still compared against TOKEN usage in
                # TokenUsageTab.jsx's live-session panel (SessionContext.jsx/
                # the bottom "keys" section) -- the same tokens-vs-requests
                # unit mismatch §1a fixed for get_quota_snapshot() exists
                # here too, just not fixed as part of this patch. Flagging
                # for a follow-up rather than expanding this one.
                "daily_limit": QUOTA_CONFIG.get(provider, {}).get(model, {}).get("rpd") if model else None,
                "requests_used_today": current["requests"],
                "tier": tier,
                "path": path,
                "domain": domain,
                "workspace_id": workspace_id,
            },
        )
    except Exception as exc:
        print(f"  [{agent_name}] usage logging failed (non-fatal): {exc}")


def _log_usage(provider: str, key_id: str, usage, session_id: str, tier, path, agent_name: str,
               domain: str = None, model: str = None) -> None:
    """Internal adapter used by generate_text()'s chat-completion call
    sites: extracts a token count out of whatever usage shape the
    provider returned (SDK object with .total_tokens, or a plain dict
    with "total_tokens"), then delegates to the public log_usage() above.

    usage may be an SDK object (groq/mistral -- has
    .total_tokens as an attribute) or a plain dict (cloudflare, when
    present at all -- has "total_tokens" as a key), or None entirely.
    Any of these still result in the request being logged now -- only the
    token count is best-effort.

    model (quota-reality fix, §1): the model string this specific chain
    step called -- generate_text() already has it in scope as `model` at
    both call sites, just forwarded through here and into log_usage().

    Phase 3c: the actual extraction now lives in the shared
    _extract_total_tokens() helper (above _LEDGER_WAIT_CAP_SECONDS) --
    record_usage() needs the identical tolerant unwrap, so it's factored
    out rather than copied a second time."""
    tokens = _extract_total_tokens(usage)
    log_usage(provider, key_id, tokens, session_id=session_id, tier=tier, path=path,
              agent_name=agent_name, domain=domain, model=model)
    # Audit fix 2026-09-25: feed the per-run token budget (eo/run_guard.py) with
    # the REAL usage the provider reported, so a run can pause and ask for
    # permission once it has spent its allowance -- see run_guard's docstring.
    if session_id and tokens:
        try:
            from eo import run_guard
            run_guard.add_tokens(session_id, tokens)
        except Exception as _rg_exc:
            print(f"  [llm_client] run_guard token accounting failed (non-fatal): {_rg_exc}")


# --------------------------------------------------------------------------
# Cost-per-task + latency logging.
#
# Everything above (log_usage/_log_usage) answers "how many tokens has this
# account used today" -- a TTL'd, per-(provider, key_id, date) Upstash
# counter, read-modify-written on every call and built for
# quota_sentinel.py's rate-limit checks. It's good at that. It cannot
# answer "what did task X cost end to end" or "what's p95 latency for
# report_writer on Groq" -- by the time anything reads that key, this
# call's contribution has already been folded into the day's running
# total, and there's no wall-clock timing or dollar figure in it at all,
# only a token sum.
#
# This section is the fix: a small, hardcoded $/token price table
# (provider+model, input vs. output priced separately -- they're rarely
# the same rate) and a one-row-per-call write to a real Postgres table
# (llm_call_log, migration 0008) via eo/db.py's existing connection pool
# -- durable and queryable, unlike a TTL'd KV entry. _record_call_log()
# below rides alongside _log_usage()'s own two call sites (_run_chain_step()
# for the non-streaming path, _walk_chain_once_stream()'s "done" branch for
# streaming) -- called right next to it, never in place of it: the Upstash
# counter above still feeds quota_sentinel.py's live gating, this just also
# lands a durable row for offline cost/latency queries. Nothing about the
# agent call path itself changes, and this follows the exact same
# "never raises, never blocks the real call it's describing" discipline
# log_usage() above already does.
# --------------------------------------------------------------------------

# $ per 1,000,000 tokens, input vs. output priced separately, keyed by the
# same (provider, model) strings this module's own CHAIN definitions use.
# Hardcoded on purpose, same posture as QUOTA_CONFIG elsewhere in this
# codebase: a verified figure or nothing, never a guess. Source each number
# from the provider's own current pricing page before trusting it, and
# re-check whenever a chain is repointed at a different model -- this table
# does NOT update itself, and a stale entry silently under/over-states real
# spend rather than erroring.
#
# huggingface is deliberately absent: the HF Inference router is
# provider-passthrough (a given call can land on a different backend, at a
# different rate, than the last one on the same model string), so a single
# $/token figure here would misattribute cost some fraction of the time --
# worse than the honest "unknown" an absent entry produces downstream (see
# _compute_cost_usd()'s docstring). Add it back only once there's a real
# per-backend rate to key on, not a single average.
#
# PV-06 (rule 7: prices come from the provider's own page, dated here). Read on
# 2026-12-10; re-open each page when you re-check:
#   groq gpt-oss-120b / -20b  console.groq.com/docs/models (stored copy of
#       2026-12-10): $0.33 / $0.71 and $0.17 / $0.36. Groq raised both on
#       2026-12-01; the guide (2026-11-18) and the older rows here still held
#       $0.15 / $0.60 (0.75) and $0.075 / $0.30.
#   anthropic claude-haiku-5-5  platform.claude.com/docs/en/models/haiku-5-5/
#       overview: the SHORT tier (prompts up to 100,000 tokens) is below; the
#       long-prompt tier ($0.50 / $2.50, whole request) is `long_prompt` in
#       config/credits.json and is applied by _compute_cost_usd().
#   gemini gemini-3.1-flash-lite  Google's launch post: $0.25 / $1.50.
_TOKEN_PRICES_PER_MILLION = {
    "groq": {
        "openai/gpt-oss-120b":  {"input": 0.33, "output": 0.71},      # PV-06: was 0.15 / 0.75
        "openai/gpt-oss-20b":   {"input": 0.17, "output": 0.36},      # PV-06: new row (was only in credits.json)
        "qwen/qwen3.6-27b":     {"input": 0.29, "output": 0.59},
        "llama-3.1-8b-instant": {"input": 0.05, "output": 0.08},
    },
    "mistral": {
        "mistral-medium-latest": {"input": 0.40, "output": 2.00},
        "mistral-small-latest":  {"input": 0.10, "output": 0.30},
    },
    "gemini": {
        "gemini-3.6-flash":      {"input": 0.15, "output": 0.60},
        "gemini-3.1-flash-lite": {"input": 0.25, "output": 1.50},     # PV-06: was 0.075 / 0.30
    },
    "anthropic": {
        "claude-haiku-5-5": {"input": 0.10, "output": 0.50},          # PV-06: short tier; long row in credits.json
    },
    "openrouter": {
        "openrouter/free": {"input": 0.0, "output": 0.0},
    },
    "cloudflare": {
        # Converted from Workers AI's Neurons pricing for the one model
        # this repo's chains actually pin -- see the module docstring's
        # CLOUDFLARE CAVEAT: usage is frequently absent from this
        # provider's response entirely, so this entry often goes unused
        # regardless of how accurate it is.
        "@cf/meta/llama-3.3-70b-instruct-fp8-fast": {"input": 0.29, "output": 2.25},
    },
}


def _compute_cost_usd(provider: str, model: str, input_tokens, output_tokens) -> "float | None":
    """Looks up `_TOKEN_PRICES_PER_MILLION[provider][model]` and prices this
    call. Returns None -- not 0.0 -- whenever the cost genuinely isn't
    knowable: no model string, no price-table entry for this
    provider/model (huggingface, or any model not yet added to the table
    above), or no token counts at all. None flows through to a NULL
    cost_usd column rather than a misleading "this call cost nothing,"
    which a downstream SUM(cost_usd) query would otherwise silently treat
    as free instead of unpriced -- see _record_call_log()'s docstring.

    This figure has no cache discount: every prompt token is priced as a plain
    one, so it is a list-price upper bound. eo/credits.py prices the cache.

    A provider/model WITH a table entry but only a partial token split
    (e.g. output_tokens present, input_tokens not) still prices whichever
    half is known and treats the missing half as zero for this call only
    -- that's a real, if incomplete, lower-bound figure, not an unknown
    one, so it's returned rather than nulled out."""
    if not model or not provider:
        return None
    prices = _TOKEN_PRICES_PER_MILLION.get(provider, {}).get(model)
    if prices is None:
        return None
    # PV-06: over a model's long-prompt threshold the whole request is priced at
    # its long row (config/credits.json). `input_tokens` is the total prompt.
    long_row = _credits.long_prompt_prices(provider, model, input_tokens)
    if long_row is not None:
        prices = long_row
    if input_tokens is None and output_tokens is None:
        return None
    cost = 0.0
    if input_tokens is not None:
        cost += (input_tokens / 1_000_000) * prices["input"]
    if output_tokens is not None:
        cost += (output_tokens / 1_000_000) * prices["output"]
    return round(cost, 8)


def _record_call_log(*, provider: str, model: str, key_id: str, agent_name: str,
                      session_id: "str | None", tier, path: "str | None", domain: "str | None",
                      usage, elapsed_ms: "float | None", finish_reason: "str | None" = None,
                      error: "str | None" = None) -> None:
    """One row per LLM call, written to Postgres (llm_call_log, migration
    0008) -- the durable, queryable record this module's Upstash-backed
    log_usage() above cannot provide (see the module section docstring
    just above _TOKEN_PRICES_PER_MILLION). Called from the same two
    chat-completion call sites as _log_usage() -- _run_chain_step() and
    _walk_chain_once_stream()'s "done" branch -- immediately alongside it,
    with the same provider/model/key/session_id/tier/path/domain/usage
    already in scope there; nothing new needs threading through the chain
    walk to call this.

    `elapsed_ms` is wall-clock time for the real network call only (the
    caller times strictly around call_fn()/the streamed request, from
    dispatch to response) -- it deliberately does NOT include the
    pre-flight ledger-gate wait (_ledger_gate()'s own
    same_step_ledger_wait_elapsed, already tracked and printed
    separately in _run_chain_step()) or any sleep-and-retry time from a
    prior failed attempt on this same step. This is "how long did the
    provider take to answer," not "how long did this step take
    end-to-end including our own throttling" -- the two are useful for
    different questions and conflating them would make the latency
    figure this table exists to provide less trustworthy, not more.

    input_tokens/output_tokens/cost_usd come from the same
    _usage_details_from_usage()/_compute_cost_usd() this module already
    uses elsewhere (D1 patch 2's Langfuse export, Phase 4's "neurons"
    reservation truing) -- one tolerant unwrap of `usage`, not a second,
    separately-drifting copy of it. All three columns are nullable and
    left NULL (not 0) whenever the underlying figure isn't knowable for
    this call, same "unknown stays unknown" posture as the rest of this
    module's usage/cost handling.

    Never raises, and never blocks the real call it's describing -- same
    contract log_usage() above already documents for itself. A missing
    DATABASE_URL, a pool timeout, a migration that hasn't been applied
    yet: all degrade to one printed, non-fatal warning line, exactly like
    a failed Upstash write would for log_usage().

    trusted=True on the db.cursor() call (see eo/db.py's own docstring
    for what that flag does and does not grant): this table has no
    owner_id / per-user scoping at all -- see migration 0008's own header
    comment for why -- and every call site here runs deep inside the LLM
    fallback chain with no acting user_id in scope to pass even if the
    table did check one."""
    try:
        usage_details = _usage_details_from_usage(usage) or {}
        input_tokens = usage_details.get("input")
        output_tokens = usage_details.get("output")
        total_tokens = usage_details.get("total")
        if total_tokens is None and (input_tokens is not None or output_tokens is not None):
            total_tokens = (input_tokens or 0) + (output_tokens or 0)
        cost_usd = _compute_cost_usd(provider, model, input_tokens, output_tokens)
        latency_ms = round(elapsed_ms) if elapsed_ms is not None else None
        with _call_log_db.cursor(trusted=True) as cur:
            cur.execute(
                """
                insert into llm_call_log
                    (session_id, agent_name, provider, model, key_id, tier, path, domain,
                     input_tokens, output_tokens, total_tokens, cost_usd, latency_ms,
                     finish_reason, error)
                values
                    (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (session_id, agent_name, provider, model, key_id, tier, path, domain,
                 input_tokens, output_tokens, total_tokens, cost_usd, latency_ms,
                 finish_reason, error),
            )
    except Exception as exc:
        print(f"  [{agent_name}] call-cost logging failed (non-fatal): {exc}")


def _record_usage_ledger(*, provider: str, model: "str | None", agent_name: str,
                          session_id: "str | None", usage) -> None:
    """S01 -- one row per real LLM call in the shared usage ledger
    (usage_ledger, migration 0012), written right next to
    _record_call_log() at the same two call sites. The two tables answer
    different questions and are written independently: llm_call_log is
    internal cross-user cost/latency telemetry with no user column;
    usage_ledger is the per-account, per-surface metering record behind
    GET /api/usage and the credit pool.

    Who the call is FOR is not known here -- no acting user is threaded
    through the fallback chain -- so eo/usage_ledger.record_call() asks
    eo/usage_context.py, which resolves it from the calling thread's scope
    or, on a thread-pool worker, from the session_id this call already
    carries. A call with no owning account is stored as surface 'system'.

    Token counts and cost come from the same _usage_details_from_usage()
    / _compute_cost_usd() _record_call_log() uses, not a second copy;
    only the cached-token read is new (usage_ledger.cached_tokens_from_
    usage()).

    FAIL-OPEN, same contract as _record_call_log() above: never raises and
    never blocks the call it describes. The extra `except` here is for
    anything that could go wrong BEFORE record_call()'s own guard (the
    usage unwrap, the price lookup) -- a ledger problem must never fail a
    user's call."""
    try:
        usage_details = _usage_details_from_usage(usage) or {}
        input_tokens = usage_details.get("input")
        output_tokens = usage_details.get("output")
        _usage_ledger.record_call(
            provider=provider, model=model, session_id=session_id,
            input_tokens=input_tokens, output_tokens=output_tokens,
            cost_usd=_compute_cost_usd(provider, model, input_tokens, output_tokens),
            usage=usage, agent_name=agent_name,
        )
    except Exception as exc:
        print(f"  [{agent_name}] usage-ledger logging failed (non-fatal): {exc}")


# CO5 follow-up -- spot-check probe for the groq
# stream_options={"include_usage": True} question flagged in
# stream_completion()'s docstring point 4. This does NOT fix anything by
# itself (there's nothing to fix without seeing a real response); it just
# makes the spot-check loud and easy to run once live keys are flipped on,
# instead of the shape mismatch silently resulting in tokens=None the way
# _log_usage() above degrades by design for every other caller.
_USAGE_SHAPE_PROVIDERS_TO_WATCH = ("groq",)


def _probe_usage_shape(provider: str, model: str, usage, agent_name: str) -> None:
    """Called once per streamed step, right after a step finishes, with
    whatever `usage` stream_completion() collected off the trailing
    usage-only SSE chunk (see point 4). Only asserts/warns for the two
    providers that haven't been spot-checked yet -- silent no-op for
    mistral/gemini/huggingface, which go through the same `openai` SDK
    client that's already confirmed to accept the kwarg.

    Three loud outcomes, each printed with a distinct tag so they're easy
    to grep for once real keys are running:

      [USAGE-PROBE][MISSING]  -- usage is None. Either the TypeError
      fallback silently dropped stream_options (SDK rejected the kwarg),
      or the SDK accepted it but never sent a usage-only trailing chunk.
      Both mean tokens=None is being logged for every call right now.

      [USAGE-PROBE][UNKNOWN-SHAPE] -- usage came back as something that's
      neither an object with .total_tokens nor a dict with "total_tokens".
      _log_usage() will silently coerce this to tokens=None too; this
      makes that visible instead so the extraction logic above can be
      extended for the actual shape.

      [USAGE-PROBE][OK] -- total_tokens was found and extracted cleanly.
      Printed once so a successful spot-check is unambiguous in the logs,
      not just an absence of warnings.

    Never raises -- a probe that could itself break the stream would
    defeat the point (see _log_usage's "never raises" contract, which
    this mirrors)."""
    if provider not in _USAGE_SHAPE_PROVIDERS_TO_WATCH:
        return
    try:
        if usage is None:
            print(f"  [{agent_name}] [USAGE-PROBE][MISSING] {provider}:{model} -- "
                  f"no usage object came back on this streamed call. Either "
                  f"stream_options={{'include_usage': True}} was rejected (TypeError "
                  f"fallback path, see stream_completion() point 4) or the SDK accepted "
                  f"it but sent no trailing usage chunk. tokens is being logged as None "
                  f"for this call right now.")
            return
        tokens = getattr(usage, "total_tokens", None)
        shape = "attr" if tokens is not None else None
        if tokens is None and isinstance(usage, dict):
            tokens = usage.get("total_tokens")
            shape = "dict" if tokens is not None else None
        if tokens is None:
            print(f"  [{agent_name}] [USAGE-PROBE][UNKNOWN-SHAPE] {provider}:{model} -- "
                  f"usage object came back as {type(usage).__name__!r} ({usage!r}) but "
                  f"no .total_tokens attribute or 'total_tokens' dict key was found on "
                  f"it. _log_usage() is silently logging tokens=None for this shape.")
        else:
            print(f"  [{agent_name}] [USAGE-PROBE][OK] {provider}:{model} -- "
                  f"total_tokens={tokens} extracted via {shape} shape.")
    except Exception as exc:
        # The probe itself must never be the thing that breaks a live
        # stream during the spot-check -- report and move on.
        print(f"  [{agent_name}] [USAGE-PROBE][ERROR] {provider}:{model} -- "
              f"probe raised {exc!r} while inspecting usage; ignoring.")


# Audit fix 2026-09-25 -- cooldown bounds used by the no-sleep rate-limit path.
_RATE_LIMIT_COOLDOWN_MIN_SECONDS = float(os.getenv("LLM_RATE_LIMIT_COOLDOWN_MIN", "15"))
_RATE_LIMIT_COOLDOWN_MAX_SECONDS = float(os.getenv("LLM_RATE_LIMIT_COOLDOWN_MAX", "120"))
_ZERO_QUOTA_COOLDOWN_SECONDS = float(os.getenv("LLM_ZERO_QUOTA_COOLDOWN", "3600"))
_MAX_RATE_LIMIT_RETRIES = 5  # Bug fix (2026-08-25 CI hang): cap how many
# times a single chain step will sleep-and-retry-in-place on
# RATE_LIMIT_WINDOW before giving up. Mirrors _MAX_REQUEST_TOO_LARGE_RETRIES
# below for CONTEXT_LENGTH_EXCEEDED. Without this cap, a single-step chain
# (e.g. provider_override forcing exactly one provider/model) can never
# satisfy _decide_ledger_action()'s "reroute" branch -- there is no later
# step in the chain to have headroom -- so every RATE_LIMIT_WINDOW failure
# unconditionally falls into the "wait" branch and _handle_transient_error()
# retries the same key/model forever. In production, with several chain
# steps, this rarely bites because reroute usually finds headroom elsewhere
# well before it would matter. In CI, with provider_override pinning a
# single Groq key/model, it manifested as an unbounded retry loop that only
# stopped when promptfoo's external eval timeout killed the worker -- zero
# api calls ever reaching the grading key (generation never returned), ~100+
# calls burned on the generation key (each retry is a real request), and a
# spike of ambiguous 413s that classify_error() (correctly, per its own
# documented policy) buckets as RATE_LIMIT_WINDOW rather than
# CONTEXT_LENGTH_EXCEEDED. Once this cap is hit, raise a clean RuntimeError
# instead of looping -- see the RATE_LIMIT_WINDOW branch of
# _handle_transient_error() below.
_MAX_REQUEST_TOO_LARGE_RETRIES = 2  # Fix D2: cap how many times a single
# chain step will be retried in place after a 413 "request too large"
# (see classify_error()'s CONTEXT_LENGTH_EXCEEDED bucket / 3d, and
# _shrink_prompt_for_retry() below) before generate_text() gives up on
# that step and moves on (or, if it's the last step, raises).
# _shrink_prompt_for_retry() computes its cut from
# the provider's own stated Limit/Requested figures, so this should
# converge within a single retry in the common case -- 2 is a safety
# margin for a provider whose accounting isn't a 1:1 match for
# len(user_content) (e.g. a very different tokenizer), not an
# expectation that it normally takes both attempts.

_MAX_CONTINUATIONS = 2  # Fix C: cap how many times one call will chase a
# "length" cutoff before just returning what it has. Bounded independently
# of chain length: a chain can be up to MAX_CHAIN_STEPS (3) long for
# *account* fallback reasons alone, so without this cap a pathologically
# short max_tokens setting could burn the whole chain on continuations
# and leave nothing for a genuine 429/5xx to fall back to.

# Root Cause A fix (2026-08-16 reliability audit): every call through
# _call_step()/_call_cloudflare_step() previously left max_tokens unset
# entirely, so it silently rode on whatever short default the provider/
# SDK applies. That's the actual reason truncation (finish_reason ==
# "length") was showing up on almost every agent in the chain rather
# than one flaky call -- Fix C's continuation handoff was recovering
# from a self-inflicted ceiling, not a real provider limit. Reasoning-
# flavored models (e.g. groq's qwen/qwen3.6-27b, used by both
# eo/inspector.py and hardware_speccer.py's fallback chain) make this
# worse: they spend part of that budget on invisible <think> tokens
# before ever emitting the real answer, so a flat default isn't enough
# for them specifically.
#
# DEFAULT_MAX_TOKENS / REASONING_MODEL_MAX_TOKENS are floors applied
# automatically per step via _max_tokens_for() below -- a chain step
# that wants a different budget can still set its own "max_tokens" key
# (see generate_text()'s chain-shape docstring), which always wins.
DEFAULT_MAX_TOKENS = 8192
REASONING_MODEL_MAX_TOKENS = 16384
_REASONING_MODEL_HINTS = ("qwen3.6", "qwen/qwen3.6", "-thinking", "r1", "deepseek-r1")

# Quota-reality fix, Root Cause A follow-up (2026-08-27 audit): these two
# flat constants above were picked independently of QUOTA_CONFIG and were
# never checked against it -- qwen/qwen3.6-27b (tpm=8000) got the 16384
# REASONING ceiling reserved for it, more than double its entire per-minute
# budget, before a single prompt token was added; openai/gpt-oss-120b and
# llama-3.1-8b-instant (tpm=8000/6000) got the flat 8192 default, which is
# already over or nearly over budget alone. Any chain step calling one of
# these without its own explicit step["max_tokens"] override was
# guaranteed to 413 on any input, independent of prompt size.
#
# _MAX_TOKENS_SAFETY_MARGIN is reserved headroom for the prompt itself
# (system + user content) plus provider overhead, since this function is
# called before the prompt is estimated/known at the call site -- without
# reserving *some* room here, capping max_tokens at exactly tpm would still
# guarantee a 413 the moment any nonzero prompt is added. 1500 tokens is a
# conservative floor for this repo's agents (short-to-medium prompts); a
# chain step with a genuinely larger prompt should set its own
# step["max_tokens"] rather than rely on this fallback.
_MAX_TOKENS_SAFETY_MARGIN = 1500


def _anthropic_max_tokens_for(model: str, step: "dict | None") -> int:
    """PV-02: the max_tokens budget for an Anthropic step. The caller's
    step["max_tokens"] (or DEFAULT_MAX_TOKENS) plus room for hidden thinking
    at the step's effort level (_reasoning_headroom), never above the
    catalog's max_output_tokens for the model. The catalog figure is a
    CEILING, not the default: Anthropic output-token rate limits are
    estimated from max_tokens at dispatch, and a non-streaming request with
    a huge max_tokens is slower to time out. A model the catalog does not
    know gets no ceiling."""
    base = (step or {}).get("max_tokens") or DEFAULT_MAX_TOKENS
    budget = base + _reasoning_headroom("anthropic", model, step)
    ceiling = _catalog_max_output_tokens("anthropic", model)
    return min(budget, ceiling) if ceiling else budget


def _max_tokens_for(provider: str, model: str, step: dict) -> int:
    """Resolves the max_tokens budget for one chain step. An explicit
    step["max_tokens"] (set by the caller's chain definition) always
    wins.

    Otherwise, resolves a model-family default (REASONING_MODEL_MAX_TOKENS
    for a model matching _REASONING_MODEL_HINTS, DEFAULT_MAX_TOKENS
    otherwise) and then caps it at QUOTA_CONFIG[provider][model]'s real
    verified "tpm" figure minus _MAX_TOKENS_SAFETY_MARGIN, when that figure
    is known -- see the Root Cause A follow-up comment above
    _MAX_TOKENS_SAFETY_MARGIN for why the flat defaults alone were
    guaranteed to exceed several models' entire per-minute budget. Falls
    back to the flat model-family default, uncapped, only when this
    provider/model has no verified tpm figure in QUOTA_CONFIG at all --
    same "no verified number -> don't fabricate one" posture
    rate_ledger._tpm_limit_for() already documents.

    See the Root Cause A comment above _MAX_CONTINUATIONS for why this
    function exists in the first place."""
    if provider == "anthropic":
        return _anthropic_max_tokens_for(model, step)
    # PV-08: a step whose effort was resolved from the run mode (step["effort"],
    # see _step_with_effort) gets room for its hidden reasoning on top of the
    # budget, never above the catalog's max_output_tokens. headroom is 0 for
    # every step without "effort" and for Groq's "low", so those are unchanged.
    headroom = _reasoning_headroom(provider, model, step)

    def _within_catalog(total: int) -> int:
        ceiling = _catalog_max_output_tokens(provider, model) if headroom else None
        return min(total, ceiling) if ceiling else total

    explicit = step.get("max_tokens") if step else None
    if explicit:
        return _within_catalog(explicit + headroom)
    model_lower = (model or "").lower()
    default = (REASONING_MODEL_MAX_TOKENS
               if any(hint in model_lower for hint in _REASONING_MODEL_HINTS)
               else DEFAULT_MAX_TOKENS)
    default += headroom
    tpm_limit = rate_ledger._tpm_limit_for(provider, model)
    if tpm_limit is None:
        return _within_catalog(default)
    capped = tpm_limit - _MAX_TOKENS_SAFETY_MARGIN
    if capped <= 0:
        # tpm itself is smaller than the safety margin (shouldn't happen
        # with today's QUOTA_CONFIG figures, but don't emit a <=0
        # max_tokens if it ever does) -- fall back to whatever's smaller
        # of the flat default and the raw tpm figure.
        capped = min(default, tpm_limit)
    return _within_catalog(max(1, min(default, capped)))


def _estimate_tokens_for_call(system_prompt: str, user_content: str) -> int:
    """Phase 3 (§PHASE 2 'Pre-flight estimation') -- rough chars/4
    heuristic. Doesn't need to be exact, only good enough to gate
    rate_ledger.can_proceed() before a call goes out; record_usage()
    (fed from the real usage object after the call returns) is what
    keeps the ledger's sliding window accurate over time regardless of
    how rough this pre-flight guess is."""
    return (len(system_prompt or "") + len(user_content or "")) // 4


def _extract_total_tokens(usage) -> "int | None":
    """Phase 3c -- pulled out of _log_usage() (below) so the same
    tolerant unwrap (SDK object with .total_tokens, or a plain dict
    with "total_tokens", or neither) is shared between _log_usage()'s
    dashboard logging and record_usage()'s ledger bookkeeping instead
    of two copies of the same three lines drifting apart. usage may
    legitimately be None (no usage object came back at all -- the
    Cloudflare gap the module docstring describes, or any other
    provider hiccup); that's not an error, just "nothing to record"."""
    if usage is None:
        return None
    tokens = getattr(usage, "total_tokens", None)
    if tokens is None and isinstance(usage, dict):
        tokens = usage.get("total_tokens")
    return tokens


# Phase 3c -- provider-reported rate-limit header names this module has
# actually seen (Groq, and the OpenAI-compatible providers
# riding _get_mistral()/_get_gemini()/_get_huggingface()'s base_url
# trick all use the same OpenAI-style x-ratelimit-* header names).
# Cloudflare's REST response isn't confirmed to send any of these --
# see _call_cloudflare_step()'s Phase 3c docstring note -- so a
# Cloudflare header mapping just won't match and this falls through to
# all-None, which record_headroom() already treats as a no-op.
_HEADROOM_REMAINING_TOKENS_HEADERS = ("x-ratelimit-remaining-tokens",)
_HEADROOM_REMAINING_REQUESTS_HEADERS = ("x-ratelimit-remaining-requests",)
# Reset can come back as a plain seconds figure ("60") or a duration
# string ("1m0s", "30s") depending on provider -- Groq (and the OpenAI-
# compatible providers) use the duration-string form.
_HEADROOM_RESET_TOKENS_HEADERS = ("x-ratelimit-reset-tokens",)
_HEADROOM_RESET_REQUESTS_HEADERS = ("x-ratelimit-reset-requests",)
_RESET_DURATION_RE = re.compile(
    r"(?:(?P<minutes>\d+(?:\.\d+)?)m)?(?:(?P<seconds>\d+(?:\.\d+)?)s)?$")


def _parse_reset_seconds(raw: "str | None") -> "float | None":
    """Best-effort parse of a reset header value into seconds. Accepts
    a bare number ("60", "60.0") or Groq/OpenAI-style duration strings
    ("1m0s", "30s", "2m"). Returns None (never raises) on anything that
    doesn't match either shape -- can_proceed()'s caller-side fallback
    (a flat 5.0s guess, see its own docstring) covers that case."""
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        pass
    match = _RESET_DURATION_RE.match(raw.strip())
    if not match or not (match.group("minutes") or match.group("seconds")):
        return None
    minutes = float(match.group("minutes") or 0)
    seconds = float(match.group("seconds") or 0)
    return minutes * 60 + seconds


def _extract_headroom_from_headers(headers) -> "tuple[int|None, int|None, float|None]":
    """Phase 3c -- parses whatever provider-reported rate-limit headers
    are present into rate_ledger.record_headroom()'s
    (remaining_tokens, remaining_requests, reset_seconds) shape.

    Never raises: any missing/malformed header just falls through to
    None for that field, same fail-open posture as everything else this
    phase touches (see rate_ledger's own module docstring). `headers`
    may be a requests CaseInsensitiveDict (cloudflare branch) or an
    httpx-style Headers mapping (SDK branch, off raw_response.headers)
    -- both support case-insensitive .get(), which is all this needs.
    Picks the SMALLER of the tokens/requests reset windows when both are
    present, since that's the soonest point *either* ceiling frees up,
    and can_proceed() only needs one wait figure back out."""
    try:
        if not headers:
            return None, None, None

        def _int_header(names):
            for name in names:
                value = headers.get(name)
                if value is not None:
                    try:
                        return int(float(value))
                    except (TypeError, ValueError):
                        return None
            return None

        remaining_tokens = _int_header(_HEADROOM_REMAINING_TOKENS_HEADERS)
        remaining_requests = _int_header(_HEADROOM_REMAINING_REQUESTS_HEADERS)

        reset_candidates = []
        for names in (_HEADROOM_RESET_TOKENS_HEADERS, _HEADROOM_RESET_REQUESTS_HEADERS):
            for name in names:
                parsed = _parse_reset_seconds(headers.get(name))
                if parsed is not None:
                    reset_candidates.append(parsed)
        reset_seconds = min(reset_candidates) if reset_candidates else None

        return remaining_tokens, remaining_requests, reset_seconds
    except Exception as parse_exc:
        print(f"  [rate_ledger] header headroom parse failed (non-fatal): {parse_exc}")
        return None, None, None


# Phase 3b -- hard ceiling on how long a single gated call will sleep
# before retrying, regardless of what rate_ledger.can_proceed() suggests.
# Bounds worst-case added latency from a single step's wait/reroute
# decision; a suggested_wait_seconds bigger than this (e.g. a whole
# window's worth) gets capped rather than blocking the caller for real.
_LEDGER_WAIT_CAP_SECONDS = 20.0

# Bug fix (2026-08-25, CI hang part 2): _MAX_RATE_LIMIT_RETRIES bounds how
# many times a single step will sleep-and-retry-in-place, but each of
# those sleeps is independently capped at _LEDGER_WAIT_CAP_SECONDS -- so
# worst case is _MAX_RATE_LIMIT_RETRIES * _LEDGER_WAIT_CAP_SECONDS (5 *
# 20s = 100s) of sleeping alone, before any network round-trips, on a
# single chain step. That's long enough to blow through external
# harness timeouts (promptfoo's per-test 120s default) with nothing but
# a bare "Evaluation timed out" and zero diagnostic info -- worse than
# just failing fast with the real RuntimeError _handle_transient_error()
# already raises once _MAX_RATE_LIMIT_RETRIES is hit. This is a second,
# independent ceiling on the SAME loop: total wall-clock time spent
# sleeping on RATE_LIMIT_WINDOW waits for this step, checked before each
# sleep so the step can't oversleep its budget even if the retry count
# alone hasn't been exhausted yet.
_MAX_RATE_LIMIT_WAIT_BUDGET_SECONDS = 45.0

# Bug fix (2026-08-27, ledger-gate hang): _ledger_gate()'s own "no headroom
# anywhere in the chain" wait branch never got the 2026-08-25 CI-hang fix
# above -- that fix only capped the RATE_LIMIT_WINDOW retry loop further
# down in this same function (a real provider 429 coming back), which is
# a different code path from this PRE-flight estimate-based gate. Without
# its own cap, a step whose estimated prompt size just never shrinks
# (e.g. a bloated workspace-facts block that nothing trims between
# retries) sleeps and retries here forever, with no ceiling at all. Same
# two-part shape as _MAX_RATE_LIMIT_RETRIES/_MAX_RATE_LIMIT_WAIT_BUDGET_SECONDS
# above, just scoped to this sibling loop.
_MAX_LEDGER_WAIT_RETRIES = 5
_MAX_LEDGER_WAIT_BUDGET_SECONDS = 45.0

# NEW — Patch 6: cooperative-cancellation flag for graceful shutdown.
# Uvicorn's SIGINT handler can't interrupt a worker thread, so instead
# of trying to kill the thread, every blocking sleep in this module
# checks this flag first and raises a clean, catchable exception if
# it's set -- same "flag on the bus, checked at the next safe point"
# shape CO3's pause_requested already uses, just written to an
# in-process global instead of the bus (no need for cross-process
# visibility here -- this process is the one shutting itself down).
_SHUTDOWN_REQUESTED = threading.Event()


def request_shutdown() -> None:
    """Called once, from the app's SIGINT/SIGTERM handler. Every
    upcoming and in-progress time.sleep() call in this module (rate-
    limit waits) will raise ShutdownRequested at its next checkpoint
    instead of completing the sleep."""
    _SHUTDOWN_REQUESTED.set()


def shutdown_requested() -> bool:
    """Bug fix (2026-08-27, Ctrl+C audit): previously _SHUTDOWN_REQUESTED
    was only ever consulted inside this module's own _interruptible_sleep()
    -- nothing outside llm_client.py could tell a shutdown had been
    requested at all, so eo/executor.py's role-dispatch loop (and every
    other long-running non-LLM step: web_search, injection_guard, etc.)
    kept running to completion in its worker thread even after SIGINT had
    already torn down the ASGI response the frontend was waiting on. This
    is the read-only accessor executor.py now polls at its own
    role-boundary checkpoint, the same way it already polls the
    pause_requested:{session_id} bus flag."""
    return _SHUTDOWN_REQUESTED.is_set()


class ShutdownRequested(Exception):
    """Raised from inside a retry/sleep loop when request_shutdown()
    has been called. api/task_runner.py catches this at the top level
    and returns a clean 'cancelled' TaskResponse instead of letting it
    propagate as an unhandled error."""
    pass


class RunStopped(ShutdownRequested):
    """Audit fix 2026-09-25. Raised when eo/run_guard.py says this session must
    stop NOW: an explicit cancel (HTTP deadline hit, user pressed stop) or the
    hard token ceiling. Subclasses ShutdownRequested on purpose -- every
    existing `except ShutdownRequested` (api/routes/tasks.py, the executor's
    role-boundary check) already turns that into a clean 'cancelled' response
    instead of a 500, and none of the per-role degrade handlers
    (`except ChainExhaustedError/RuntimeError`) will swallow it, so a stopped
    run really does stop instead of being recorded as one more failed role."""

    def __init__(self, message: str = "run stopped", reason: str = "stopped"):
        super().__init__(message)
        self.reason = reason


class PauseRequestedMidRetry(Exception):
    """NEW — Patch 7 (fixes audit #2). Raised from _interruptible_sleep()
    when a session's pause_requested:{session_id} bus flag gets set
    mid-wait, rather than at the next role boundary. Previously the
    pause flag was only read AFTER a role finished (eo/executor.py's
    _run_loop) — this is the read that makes it visible DURING the
    20s-per-retry windows that make up most of a stuck role's
    wall-clock time. _run_chain_step() catches this and treats it like
    a role-boundary pause: snapshot execution state at the CURRENT
    (in-progress) step and stop, rather than letting the step finish
    first."""
    pass


def _interruptible_sleep(seconds: float, session_id: str = None) -> None:
    """Drop-in replacement for time.sleep() in the rate-limit retry
    path: sleeps in short slices so a shutdown request lands within
    ~0.5s instead of waiting out the full duration.

    NEW — Patch 7: also pause-aware, not just shutdown-aware, since
    both are "stop what you're doing at the next safe checkpoint"
    signals. When session_id is given, each slice also checks
    pause_requested:{session_id} on the bus and raises
    PauseRequestedMidRetry if it's been set. session_id defaults to
    None so callers with no session context (if any) keep the old
    shutdown-only behavior."""
    from memory.bus import read as bus_read   # deferred -- avoid import cycle
    remaining = seconds
    while remaining > 0:
        if _SHUTDOWN_REQUESTED.is_set():
            raise ShutdownRequested("shutdown requested during rate-limit wait")
        if session_id and bus_read(f"pause_requested:{session_id}", default=False):
            raise PauseRequestedMidRetry("pause requested during rate-limit wait")
        slice_s = min(0.5, remaining)
        time.sleep(slice_s)
        remaining -= slice_s


def _remaining_chain_headroom(chain: list, from_index: int, estimated_tokens: int):
    """Phase 3b -- cheap, read-only look-ahead used once the CURRENT
    step's can_proceed() has already reported no headroom. For every
    step after from_index, applies the same skip conditions the main
    dispatch loop below applies right before it would otherwise send
    (missing creds, active cooldown) so this never counts a step that
    couldn't actually be dispatched to anyway, then asks the ledger --
    no network call, just a bus read -- whether THAT step currently has
    headroom for the same estimated_tokens figure.

    Returns a list of (index, provider, key_id, model, ok, wait_seconds)
    tuples, one per still-eligible step, so a caller can both look for a
    reroute target (any ok=True) and, failing that, work out which of
    the remaining steps resets soonest.

    Patch I.2 follow-up: each step's own max_tokens ceiling is now
    resolved via _max_tokens_for(provider, model, step) and threaded into
    can_proceed()'s max_output_tokens param. Before this, every step got
    max_output_tokens=None regardless of gating mode -- harmless for
    "requests" steps (they ignore the param entirely), but for a
    "neurons" step (cloudflare) it meant _estimate_neurons() always fell
    back to its None-safe default rather than the step's real output
    ceiling, so the look-ahead either under- or over-stated a cloudflare
    step's actual headroom depending on that fallback's shape. As of the
    2026-08-27 root-cause audit fix, "tokens"-mode steps are no longer
    harmless to leave at None either: can_proceed()'s tokens branch now
    folds max_output_tokens into its prospective-usage check too (see
    rate_ledger.can_proceed()'s own docstring), so an accurate value here
    is what lets this look-ahead correctly rule out a step whose resolved
    completion ceiling alone would blow the remaining window. Each step's
    own max_tokens is looked up per-step (not once for the whole chain)
    since different steps can carry different explicit max_tokens
    overrides -- see _max_tokens_for()'s own docstring for why an
    explicit step["max_tokens"] always wins over the model-based
    default."""
    results = []
    for j in range(from_index + 1, len(chain)):
        step = _step_with_key_hint(chain[j])  # PV-10 interim
        provider = step["provider"]
        model = step["model"]
        if provider == "cloudflare":
            creds = _get_cloudflare_creds(step["account_id_env"], step["token_env"])
            if creds is None:
                continue
            key_id = step["account_id_env"]
        else:
            if not os.getenv(step["key_env"]):
                continue
            key_id = step["key_env"]
        if _is_cooling_down(provider, key_id, model):
            continue
        step_max_tokens = _max_tokens_for(provider, model, step)
        ok, wait = rate_ledger.can_proceed(provider, key_id, model, estimated_tokens,
                                            max_output_tokens=step_max_tokens)
        results.append((j, provider, key_id, model, ok, wait))
    return results


# Phase 9 -- separate, larger ceiling than _LEDGER_WAIT_CAP_SECONDS above.
# That constant bounds a single step's in-place retry wait; this one
# bounds the ONE bounded wait-and-recheck-the-whole-chain attempt made
# only after every step has already been tried and none worked. Kept as
# a distinct constant (not reused) since the two waits answer different
# questions -- "is it worth waiting on THIS step" vs. "is it worth
# waiting at all before giving up entirely" -- and tuning one shouldn't
# silently retune the other. Configurable per the plan's own "e.g.
# 30-60s" framing; 45s splits the difference.
#
# Audit fix 2026-09-25: DEFAULT IS NOW 0 (never sleep). Waiting 45s for a
# rate-limit window to reset just to re-run a chain that is already exhausted
# stalled every role for a minute+ (and, stacked across roles, blew through the
# 300s request deadline). Rate-limited keys are cooled down and skipped
# instantly (see _handle_transient_error), so an exhausted chain now fails fast
# and the NEXT call automatically picks the keys back up as their cooldowns
# expire. Set LLM_CHAIN_EXHAUSTION_WAIT_SECONDS>0 to restore the old behaviour.
_EXHAUSTIVE_WAIT_CAP_SECONDS = float(os.getenv("LLM_CHAIN_EXHAUSTION_WAIT_SECONDS", "0"))


def _chain_exhaustion_wait(chain: list, estimated_tokens: int, step_buckets: set,
                            session_id: str = None) -> bool:
    """Phase 9a -- the "never fail until everything is truly exhausted"
    verdict, called once generate_text()/stream_completion()'s main
    loop has fallen off the end of `chain` with nothing returned (every
    step tried, none produced output). Pure decision + the bounded
    sleep as a side effect; does NOT re-run the chain itself -- that's
    the caller's job (Phase 9b/9c), since this function has no access
    to the loop's own retry machinery and shouldn't need it.

    `step_buckets`: the set of ErrorBucket values classify_error()
    returned across every step that fell through to "next-step" during
    this call (built by the caller -- see 9b/9c's docstrings for
    exactly where). Only steps that actually failed contribute a
    bucket; a step skipped pre-dispatch for missing creds/active
    cooldown never raised an exception at all, so it contributes
    nothing here (same "only count what was actually tried" posture
    _remaining_chain_headroom() already takes for its own skip
    conditions below).

    Returns True when it's worth the caller re-trying the whole chain
    once more, False when the caller should give up and raise
    immediately. Per the plan's own acceptance criteria:
      - every step's failure classified RATE_LIMIT_WINDOW (the set is
        exactly {RATE_LIMIT_WINDOW}, never empty) -- worth a bounded
        wait: this function computes the minimum wait_seconds across
        every step via _remaining_chain_headroom(chain, -1, ...)
        (from_index=-1 -- unlike its normal 3b call site, which only
        looks AHEAD of the current step, this needs every step in the
        chain, since by now every step has already been tried), caps
        it at _EXHAUSTIVE_WAIT_CAP_SECONDS, sleeps, and returns True.
      - ANY step's failure classified PERMANENT_AUTH -- a permanently
        broken key waiting never fixes, mixed in with any other
        outcome -- returns False immediately, no sleep. (Chain steps
        that raise MALFORMED_REQUEST never reach this function at all;
        _handle_transient_error()'s "raise" action already propagates
        that one straight out of the loop -- see its own docstring.)
      - step_buckets is empty, or contains TRANSIENT_NETWORK/
        CONTEXT_LENGTH_EXCEEDED alongside RATE_LIMIT_WINDOW -- also
        False. This is a deliberately conservative default beyond what
        the plan's own bullet spells out verbatim (it only names the
        two pure cases): a mixed bag of failure reasons means at least
        one step failed for a reason a wait can't fix either, so
        waiting on the CHANCE that only the rate-limited ones matter
        would be optimistic rather than principled. Revisit only with
        real data showing mixed-bucket exhaustion is common enough to
        be worth a more granular (per-step, not whole-chain) verdict.
    """
    if _EXHAUSTIVE_WAIT_CAP_SECONDS <= 0:
        return False   # fail fast -- see _EXHAUSTIVE_WAIT_CAP_SECONDS
    if step_buckets != {ErrorBucket.RATE_LIMIT_WINDOW}:
        return False

    look_ahead = _remaining_chain_headroom(chain, -1, estimated_tokens)
    if not look_ahead:
        # Nothing left that's even dispatchable (every step missing
        # creds or mid-cooldown) -- waiting changes nothing here either.
        return False

    wait_seconds = min(w for (_j, _p, _k, _m, _ok, w) in look_ahead)
    wait_seconds = min(wait_seconds, _EXHAUSTIVE_WAIT_CAP_SECONDS)
    print(f"  [llm_client] chain exhausted -- every step is rate-limited "
          f"with no immediate headroom anywhere, but the soonest reset "
          f"is ~{wait_seconds:.1f}s away -- waiting that long "
          f"(capped at {_EXHAUSTIVE_WAIT_CAP_SECONDS:.0f}s) before "
          f"re-checking the whole chain once more, instead of failing "
          f"outright.")
    _interruptible_sleep(wait_seconds, session_id=session_id)   # CHANGED — Patch 7: now pause-aware too
    return True


def _decide_ledger_action(chain: list, index: int, current_wait: float,
                           estimated_tokens: int) -> "tuple[str, float]":
    """Phase 3 (§PHASE 3, the 'If NOT OK' branch) -- shared by both the
    cloudflare and SDK-shaped dispatch loops below so the reroute-vs-wait
    decision itself isn't duplicated in two places.

    Returns ("reroute", 0.0) when some later, still-eligible step in the
    chain already has headroom right now -- the caller should skip
    sending on the current step entirely and fall through to that next
    step instead, same as this codebase's existing "falling back to next
    in chain" pattern on a hard failure.

    Returns ("wait", wait_seconds) when nothing downstream has headroom
    either. wait_seconds is the smaller of _LEDGER_WAIT_CAP_SECONDS and
    the soonest reset among the current step and every remaining step
    checked -- i.e. "the step with the soonest reset" from the plan,
    whichever step that turns out to be. The caller retries the CURRENT
    step after sleeping rather than jumping straight to that other step
    (the chain is walked in order elsewhere in this function); waiting
    only as long as the best-case step needs, rather than the current
    step's own possibly-longer suggested wait, means the next gate check
    re-evaluates sooner instead of over-sleeping."""
    ahead = _remaining_chain_headroom(chain, index, estimated_tokens)
    if any(ok for (_j, _p, _k, _m, ok, _w) in ahead):
        return "reroute", 0.0
    candidate_waits = [current_wait] + [w for (_j, _p, _k, _m, _ok, w) in ahead]
    return "wait", min(min(candidate_waits), _LEDGER_WAIT_CAP_SECONDS)


def _ledger_gate(chain: list, index: int, provider: str, key, model: str,
                  system_prompt: str, prompt_for_step: str, label: str,
                  agent_name: str, max_tokens: "int | None" = None,
                  session_id: str = None,
                  same_step_ledger_waits: int = 0,
                  same_step_ledger_wait_elapsed: float = 0.0
                  ) -> "tuple[str, str | None, int, float]":
    """3f-1 -- shared pre-flight ledger gate, extracted verbatim from the
    duplicated cloudflare/SDK-shaped blocks in generate_text(). Reads
    ledger state AND books the provisional reservation in the same call
    (estimate -> rate_ledger.reserve() -> _decide_ledger_action()),
    sleeping in the "wait" case as a side effect.

    Bug fix (2026-08-27, ledger-gate hang): this function is no longer
    fully stateless with respect to generate_text()'s loop -- the caller
    now threads same_step_ledger_waits/same_step_ledger_wait_elapsed in
    and gets updated values back out (mirroring how the RATE_LIMIT_WINDOW
    handler further down already threads same_step_rate_limit_waits/
    same_step_rate_limit_elapsed), so this loop can enforce its own
    _MAX_LEDGER_WAIT_RETRIES / _MAX_LEDGER_WAIT_BUDGET_SECONDS ceiling
    instead of retrying forever. session_id is threaded through purely so
    the actual sleep can go through _interruptible_sleep() and become
    shutdown/pause-aware -- previously this branch used a bare time.sleep()
    that neither Ctrl+C's request_shutdown() nor the UI's Pause button
    (pause_requested:{session_id}) could ever interrupt.

    Phase 4: swaps the old read-only rate_ledger.can_proceed() for
    rate_ledger.reserve() -- same decision logic, but reserve() also
    writes the provisional booking back before returning, closing the
    race can_proceed()'s read-only check left open (see rate_ledger.py's
    Phase 4 section docstring). _decide_ledger_action()'s own
    look-ahead (_remaining_chain_headroom()) still calls the read-only
    can_proceed() for every OTHER step in the chain -- it's a cheap
    "does anything else have headroom" probe, not itself booking
    anything, so it doesn't need to reserve.

    `key` is whichever identifier this call site uses to key the ledger
    (key_id for cloudflare, key_env for the SDK-shaped branch) -- this
    function is agnostic to which one it's given.

    Returns (action, reservation_id, same_step_ledger_waits, same_step_ledger_wait_elapsed):
      ("proceed", reservation_id, ...) -- headroom confirmed and booked;
                         caller should make the call, then pass
                         reservation_id straight through to
                         _record_ledger_bookkeeping() afterwards so the
                         provisional booking gets corrected rather than
                         left as a permanent overcount.
      ("reroute", None, ...) -- caller should `break` out of this step's
                         retry loop and fall through to the next chain
                         step. Nothing was booked for this step.
      ("waited-retry", None, ...) -- caller already slept the decided
                         duration and should `continue` to retry THIS
                         step now. Nothing was booked yet either. The
                         two counters are updated and must be passed
                         back in on the next call for this same step.

    Raises RuntimeError if same_step_ledger_waits/elapsed would exceed
    _MAX_LEDGER_WAIT_RETRIES / _MAX_LEDGER_WAIT_BUDGET_SECONDS -- same
    "give up cleanly instead of looping forever" contract the
    RATE_LIMIT_WINDOW handler already has.

    `max_tokens` (Patch I.2 follow-up): the step's configured max_tokens
    ceiling (both call sites below already resolve this via
    _max_tokens_for() before building their `_call_fn` closure -- this
    just threads the same value through one more level). Only meaningful
    for a "neurons" gating-mode step (currently cloudflare only -- see
    rate_ledger.reserve()'s own docstring); every other mode ignores it,
    same "accepted but unused when it doesn't apply" convention this
    module's estimate params already follow elsewhere.
    """
    _estimated_tokens = _estimate_tokens_for_call(system_prompt, prompt_for_step)
    _ledger_ok, _ledger_wait, _reservation_id = rate_ledger.reserve(
        provider, key, model, _estimated_tokens, max_output_tokens=max_tokens)
    if _ledger_ok:
        return "proceed", _reservation_id, same_step_ledger_waits, same_step_ledger_wait_elapsed
    _action, _wait_seconds = _decide_ledger_action(
        chain, index, _ledger_wait, _estimated_tokens)
    if _action == "reroute":
        print(f"  [{agent_name}] {label} has no headroom for "
              f"~{_estimated_tokens} estimated tokens -- a later chain "
              f"step already has headroom, rerouting immediately "
              f"instead of waiting.")
        return "reroute", None, same_step_ledger_waits, same_step_ledger_wait_elapsed
    # Structural wall: this step's own input + completion budget can never fit
    # under the model's per-minute ceiling. Caller catches this and moves on to
    # the next chain step (or raises ChainExhaustedError if it was the last).
    if rate_ledger.exceeds_tpm_ceiling(provider, model, _estimated_tokens, max_tokens):
        print(f"  [{agent_name}] {label} needs ~{_estimated_tokens} "
              f"estimated input tokens + {max_tokens or 0} max output "
              f"tokens, which alone exceeds this model's tpm ceiling -- "
              f"skipping this step.")
        raise _StepUnwinnableError(
            f"{label} cannot fit under its tpm ceiling: ~{_estimated_tokens} "
            f"estimated input tokens + {max_tokens or 0} max output tokens "
            f"exceeds the model's per-minute token budget on its own. "
            f"Reduce this step's prompt size, or give it a higher-tpm "
            f"fallback earlier in the chain."
        )
    # Audit fix 2026-09-25 (no-sleep policy): this used to sleep up to
    # _LEDGER_WAIT_CAP_SECONDS x _MAX_LEDGER_WAIT_RETRIES (45s budget) retrying the
    # SAME step in place whenever nothing later in the chain had headroom.
    # Sleeping is pure wasted wall-clock: the ledger already knows this step is
    # full, so just skip it. The reservation was never booked, nothing is
    # cooled down, and the very next call re-checks this step on its own merits
    # -- "we have fallbacks, we automatically get back to it". If this was the
    # last step the caller falls off the end of the chain and fails fast.
    print(f"  [{agent_name}] {label} has no headroom for ~{_estimated_tokens} "
          f"estimated tokens (suggested wait {_ledger_wait:.1f}s) -- skipping "
          f"to the next chain step instead of sleeping.")
    return "reroute", None, same_step_ledger_waits, same_step_ledger_wait_elapsed


def _record_ledger_bookkeeping(provider: str, key, model: str, usage, headroom_headers,
                                reservation_id: "str | None" = None) -> None:
    """3f-2 -- shared post-call ledger bookkeeping, extracted verbatim
    from the duplicated cloudflare/SDK-shaped blocks in generate_text().
    Called right after _log_usage() in both branches.

    Both signals get fed regardless of which one can_proceed()/reserve()
    ends up trusting on the next call: record_headroom() with whatever
    this response's headers carried (often nothing at all for Cloudflare
    -- see _call_cloudflare_step()'s Phase 3c docstring note, and
    record_headroom() itself no-ops cleanly on an all-None reading), and
    the real token count this call actually cost feeding the
    sliding-window fallback that's the ONLY signal available whenever
    provider-reported headroom is absent or stale.

    Phase 4: that real token count is now reconciled via
    rate_ledger.release_reservation(reservation_id, actual_tokens, ...,
    dispatched=True) rather than a bare rate_ledger.record_usage() call,
    whenever `reservation_id` is given -- _ledger_gate() already booked
    an ESTIMATE into the ledger at dispatch time (Phase 4's whole point:
    closing the race between the pre-flight check and the post-hoc
    booking), so calling record_usage() again here on top of that would
    double-count the same call. release_reservation() corrects the
    existing provisional entry to the real figure instead of adding a
    second one. reservation_id is None only for a caller that bypassed
    _ledger_gate()'s reserve() entirely (none currently do -- this is a
    defensive fallback, not a live path), in which case this still falls
    back to the old plain record_usage() so bookkeeping never silently
    goes missing.

    Patch I.2 follow-up: this function is only ever called from the
    SUCCESS path (right after a real response came back -- see both
    dispatch loops below), so it always passes dispatched=True. That
    distinction used to not exist -- release_reservation() inferred
    "never dispatched" from actual_units being None, which broke
    "neurons" mode specifically: `_extract_total_tokens(usage)` is
    routinely None on a real, successful Cloudflare call (the module's
    own CLOUDFLARE CAVEAT docstring), so every such call was silently
    rolling its whole reservation back to zero instead of leaving the
    worst-case estimate standing. Also now sources
    actual_input_tokens/actual_output_tokens via
    _usage_details_from_usage(usage) -- the same tolerant unwrap D1
    patch 2 already uses for Langfuse -- so a "neurons" mode booking
    gets trued up to a real figure on the (less common but real) case
    where Cloudflare's response DOES carry a usable prompt/completion
    split. Both are None (usage entirely absent, or an SDK-shaped
    provider whose usage object has a total but no prompt/completion
    breakdown) -> release_reservation()'s neurons branch no-ops, same
    conservative fallback as before.

    Purely side-effecting -- no control flow, no loop-scoped state to
    hand back, unlike 3f-3/3f-4.

    `key` is whichever identifier this call site uses to key the ledger
    (key_id for cloudflare, key_env for the SDK-shaped branch) -- this
    function is agnostic to which one it's given.
    """
    _remaining_tokens, _remaining_requests, _reset_seconds = \
        _extract_headroom_from_headers(headroom_headers)
    rate_ledger.record_headroom(provider, key, model,
                                 _remaining_tokens, _remaining_requests, _reset_seconds)
    _actual_tokens = _extract_total_tokens(usage)
    if reservation_id is not None:
        _usage_details = _usage_details_from_usage(usage)
        _actual_input = _usage_details.get("input") if _usage_details else None
        _actual_output = _usage_details.get("output") if _usage_details else None
        rate_ledger.release_reservation(
            reservation_id, _actual_tokens,
            actual_input_tokens=_actual_input, actual_output_tokens=_actual_output,
            dispatched=True)
    elif _actual_tokens is not None:
        rate_ledger.record_usage(provider, key, model, _actual_tokens)


def _continuation_prompt(original_user_content: str, partial_text: str) -> str:
    """Fix C (reliability guide, §3 "Fix C", item 1 -- truncation
    handoff): builds the next step's prompt when the previous step's
    response was cut off by hitting max_tokens (finish_reason ==
    "length"), not by an error. The partial text is real, already-paid-
    for output -- this hands it to the next provider in the chain and
    asks it to continue exactly where generation stopped, instead of
    discarding it and starting over from scratch."""
    return (
        f"{original_user_content}\n\n"
        "--- Partial answer already generated (cut off mid-generation, "
        "not by you) ---\n"
        f"{partial_text}\n\n"
        "Continue exactly from where the partial answer above left off. "
        "Do not repeat, rephrase, or restart any part of it, and do not "
        "add any preamble, header, or acknowledgement -- just continue "
        "the text seamlessly as if it were never interrupted."
    )


def _handle_finish_reason(accumulated_text: str, full_text: str, finish_reason,
                           allow_continuation: bool, continuations_used: int,
                           is_last: bool, label: str, agent_name: str) -> "tuple[str, str, int]":
    """3f-3 -- shared finish_reason/continuation handling, extracted
    from the duplicated cloudflare/SDK-shaped blocks in generate_text():
    the three `finish_reason == "length"` branches plus the final
    `return full_text` for a complete (non-truncated) response.

    Unlike 3f-1/3f-2, this mutates loop-scoped state (`accumulated_text`,
    `continuations_used`) that lives in generate_text()'s own for-loop --
    a nested helper can't reach into the caller's loop variables
    directly, so instead of running side effects it takes the current
    values in and hands back the (possibly updated) values for the
    caller to reassign, plus a sentinel telling the caller what to do
    next.

    Returns (action, accumulated_text, continuations_used):
      action == "return"    -- finish_reason wasn't "length": this step
                                produced a complete answer. Caller
                                should `return full_text` using its own
                                already-computed full_text -- the
                                accumulated_text/continuations_used
                                values returned alongside are unchanged
                                and unused in this case.
      action == "next-step" -- caller should reassign its
                                accumulated_text/continuations_used
                                loop variables to the returned values
                                and `break` out of this step's retry
                                loop to fall through to the next chain
                                step (or end-of-chain handling, if
                                is_last).
    """
    if (finish_reason == "length" and allow_continuation
            and continuations_used < _MAX_CONTINUATIONS and not is_last):
        # Fix C: real partial output, hand it to the next step.
        print(f"  [{agent_name}] {label} truncated (finish_reason=length), "
              f"continuing on next chain step...")
        return "next-step", full_text, continuations_used + 1
    if finish_reason == "length" and not allow_continuation and not is_last:
        # Caller opted out of continuation (e.g. single-shot JSON
        # classifier) -- discard the partial text and retry the
        # *original* prompt fresh on the next step instead of splicing
        # a continuation onto it.
        print(f"  [{agent_name}] {label} truncated (finish_reason=length), "
              f"continuation disabled for this call -- discarding partial "
              f"output and retrying original prompt on next chain step...")
        return "next-step", accumulated_text, continuations_used
    if finish_reason == "length" and is_last:
        # Root Cause C fix (2026-08-16 reliability audit): previously
        # this case fell straight through to the unconditional `return
        # full_text` below with NO log line and no flag on the return
        # value -- a truncation that happened to land on the LAST chain
        # step (nothing left to hand off to, regardless of
        # allow_continuation) was silently shipped as if it were a
        # normal, complete answer. Route it through the same
        # accumulated_text path every other "ran out while truncated"
        # case already uses, so it gets the same visible "chain
        # exhausted while still truncated" log line at the bottom of
        # this function instead of vanishing.
        print(f"  [{agent_name}] {label} truncated (finish_reason=length) "
              f"on the LAST chain step -- no further step to hand off to.")
        return "next-step", full_text, continuations_used
    return "return", accumulated_text, continuations_used


def _handle_transient_error(exc, provider: str, key, model: str, chain: list, index: int,
                             is_last: bool, label: str, agent_name: str, system_prompt: str,
                             prompt_for_step: str, user_content: str, accumulated_text: str,
                             same_step_shrinks: int, session_id: str = None,
                             same_step_rate_limit_waits: int = 0,
                             same_step_rate_limit_elapsed: float = 0.0,
                             max_tokens: "int | None" = None) -> "tuple[str, str, str, int, int, float, int | None]":
    """3f-4 -- shared classify_error() exception dispatch, extracted
    from the duplicated `except _TRANSIENT_ERRORS as exc:` bodies in
    generate_text() (cloudflare/SDK-shaped branches), including the 3e
    _set_cooldown()/_set_ledger_cooldown() call sites for whichever
    bucket actually cools a key down.

    This is the riskiest of the 3f extractions: the original code uses
    `raise`, `continue`, and `break` to control the OUTER while/for loop
    directly, which a nested helper can't do on the caller's behalf. So
    instead of running that control flow itself, this returns a
    sentinel that the caller's except-block translates back into the
    real raise/continue/break, plus whatever loop-scoped state
    (`user_content`, `accumulated_text`, `same_step_shrinks`) the
    bucket's handling needs to update.

    `key` is whichever identifier this call site uses to key the
    ledger/cooldown (key_id for cloudflare, key_env for the SDK-shaped
    branch) -- this function is agnostic to which one it's given.

    `session_id` (Phase 8c, optional): forwarded to
    _record_ledger_event() for the RATE_LIMIT_WINDOW bucket's own
    reroute-vs-wait decision below -- same counter _run_chain_step()'s
    pre-flight _ledger_gate() call already feeds for the two decisions
    made before a call goes out; this covers the third, made in
    reaction to an actual rate-limit response instead. None is a safe
    default (_record_ledger_event() is itself a no-op on None), so
    every existing caller that doesn't pass one is unaffected.

    `same_step_rate_limit_waits` (bug fix, 2026-08-25): mirrors
    `same_step_shrinks`'s scoping -- caller resets it to 0 fresh for each
    new chain step and threads the returned value back in on the next
    call for the SAME step. Counts how many times this step has already
    slept-and-retried-in-place on RATE_LIMIT_WINDOW. Capped at
    _MAX_RATE_LIMIT_RETRIES; see that constant's docstring for why an
    uncapped version of this loop can spin forever on a single-step
    chain.

    `max_tokens` (Root-cause audit fix, Fix 5, 2026-08-27): the step's
    CURRENT max_tokens ceiling for this retry loop -- the caller's
    original _max_tokens_for() resolution on the first call, or whatever
    this function itself already shrank it to on a previous retry-in-
    place of the SAME step. Only the CONTEXT_LENGTH_EXCEEDED and
    unwaitable-RATE_LIMIT_WINDOW branches below touch it (via
    _shrink_max_tokens_for_retry(), alongside their existing
    _shrink_prompt_for_retry() call) -- see that function's own
    docstring for why a prompt-only shrink is not always sufficient.
    Every other branch returns it unchanged.

    Returns (action, user_content, accumulated_text, same_step_shrinks,
    same_step_rate_limit_waits, same_step_rate_limit_elapsed, max_tokens):
      action == "raise"          -- caller should bare `raise` (re-raise
                                     the exception currently being
                                     handled) -- MALFORMED_REQUEST, or
                                     RATE_LIMIT_WINDOW once
                                     _MAX_RATE_LIMIT_RETRIES is exhausted;
                                     a bare raise still works here since
                                     the caller's except-block frame is
                                     what's actually executing it, and
                                     that frame's "currently handled
                                     exception" context is unaffected by
                                     this helper call returning normally.
      action == "retry-in-place" -- caller should `continue` to retry
                                     THIS step now (a shrink was just
                                     applied, or a rate-limit wait
                                     already ran inside this call).
      action == "next-step"      -- caller should `break` to fall
                                     through to the next chain step (or
                                     off the end, if is_last).
    """
    _bucket = classify_error(exc)  # Phase 3d
    if _bucket == ErrorBucket.CONTEXT_LENGTH_EXCEEDED:
        # Unchanged Fix D/D2 shrink-and-retry-in-place logic -- a genuine
        # per-request size ceiling is the one case where shrinking the
        # prompt is the correct recovery.
        if same_step_shrinks < _MAX_REQUEST_TOO_LARGE_RETRIES:
            shrunk = _shrink_prompt_for_retry(user_content, exc)
            # Fix 5: shrink the reserved completion budget the same pass,
            # not just the prompt -- see _shrink_max_tokens_for_retry()'s
            # own docstring for why a prompt-only shrink can retry the
            # IDENTICAL oversized max_tokens forever on a model whose
            # resolved ceiling alone exceeds its real tpm (e.g. one added
            # without a QUOTA_CONFIG entry, same gap Fix 3 closes for one
            # specific model but that will recur for the next one added
            # without a verified figure).
            shrunk_max_tokens = _shrink_max_tokens_for_retry(max_tokens, exc)
            same_step_shrinks += 1
            print(f"  [{agent_name}] {label} rejected the request as too "
                  f"large ({exc.__class__.__name__}, CONTEXT_LENGTH_EXCEEDED) "
                  f"-- shrinking prompt from {len(user_content)} to "
                  f"{len(shrunk)} chars (max_tokens {max_tokens} -> "
                  f"{shrunk_max_tokens}) and retrying {label} in place "
                  f"(attempt {same_step_shrinks}/{_MAX_REQUEST_TOO_LARGE_RETRIES})...")
            # stale partial output no longer matches the shrunk prompt
            return ("retry-in-place", shrunk, "", same_step_shrinks,
                    same_step_rate_limit_waits, same_step_rate_limit_elapsed,
                    shrunk_max_tokens)
        if not is_last:
            print(f"  [{agent_name}] {label} still over context length "
                  f"after {_MAX_REQUEST_TOO_LARGE_RETRIES} in-place shrinks, "
                  f"falling back to next in chain...")
        return ("next-step", user_content, accumulated_text, same_step_shrinks,
                same_step_rate_limit_waits, same_step_rate_limit_elapsed, max_tokens)
    if _bucket == ErrorBucket.RATE_LIMIT_WINDOW:
        # Patch G1: a TPM-window 413 whose own body says "Limit X,
        # Requested Y" with Y > X can NEVER succeed by waiting -- the
        # single request already exceeds the entire per-minute budget,
        # not just the currently-used slice of it. Detect that specific,
        # unwaitable shape first and shrink immediately, reusing the same
        # machinery/markers/cap (_MAX_REQUEST_TOO_LARGE_RETRIES) the
        # CONTEXT_LENGTH_EXCEEDED branch below already uses. Falls
        # through to the normal reroute-or-wait path for every other
        # RATE_LIMIT_WINDOW case (Requested <= Limit -- a genuine "come
        # back later" quota problem, where shrinking would be pointless).
        _oversize_match = _REQUEST_TOO_LARGE_LIMIT_PATTERN.search(str(exc))
        if _oversize_match and int(_oversize_match.group("requested")) > int(_oversize_match.group("limit")):
            if same_step_shrinks < _MAX_REQUEST_TOO_LARGE_RETRIES:
                shrunk = _shrink_prompt_for_retry(user_content, exc)
                # Fix 5: same rationale as the CONTEXT_LENGTH_EXCEEDED
                # branch above -- this is precisely the "Requested >
                # Limit, unwaitable" shape a max_tokens-driven overage
                # produces (a tiny prompt plus an oversized reserved
                # completion budget together exceed the tpm ceiling), so
                # this is the branch most likely to be hit by exactly the
                # gap Fix 5 exists to close.
                shrunk_max_tokens = _shrink_max_tokens_for_retry(max_tokens, exc)
                same_step_shrinks += 1
                print(f"  [{agent_name}] {label} rate-limit 413 has "
                      f"Requested ({_oversize_match.group('requested')}) > "
                      f"Limit ({_oversize_match.group('limit')}) -- unwaitable "
                      f"by definition, shrinking prompt from "
                      f"{len(user_content)} to {len(shrunk)} chars "
                      f"(max_tokens {max_tokens} -> {shrunk_max_tokens}) and "
                      f"retrying {label} in place (attempt "
                      f"{same_step_shrinks}/{_MAX_REQUEST_TOO_LARGE_RETRIES})...")
                return ("retry-in-place", shrunk, "", same_step_shrinks,
                        same_step_rate_limit_waits, same_step_rate_limit_elapsed,
                        shrunk_max_tokens)
            print(f"  [{agent_name}] {label} still over its TPM window "
                  f"after {_MAX_REQUEST_TOO_LARGE_RETRIES} in-place shrinks "
                  f"-- falling back to next in chain...")
            return ("next-step", user_content, accumulated_text, same_step_shrinks,
                    same_step_rate_limit_waits, same_step_rate_limit_elapsed, max_tokens)
        # Audit fix 2026-09-25 (no-sleep policy). A rate limit / quota error on
        # THIS key must never make the caller wait. Cool the key down for as
        # long as the provider says (bounded), then move to the next chain step
        # IMMEDIATELY. Because the cooldown is recorded, every later call skips
        # this key without even trying it, and picks it up again on its own as
        # soon as the cooldown expires -- no sleeping, no retry-in-place.
        from utils.llm_errors import is_zero_quota
        if is_zero_quota(exc):
            # Provider says our quota on this model/region is ZERO (e.g. Gemini
            # free tier not granted): a rolling window never resets, so park
            # the key for a long time instead of re-probing it every call.
            _cooldown_seconds = _ZERO_QUOTA_COOLDOWN_SECONDS
            _why = "zero quota granted"
        else:
            _cooldown_seconds = max(
                _RATE_LIMIT_COOLDOWN_MIN_SECONDS,
                min(float(_retry_after_seconds(exc)), _RATE_LIMIT_COOLDOWN_MAX_SECONDS))
            _why = f"rate-limit window, cooling down ~{_cooldown_seconds:.0f}s"
        _set_ledger_cooldown(provider, _model_cooldown_id(key, model), _cooldown_seconds)
        print(f"  [{agent_name}] {label} (key {key}) hit {exc.__class__.__name__} ({_why}) -- "
              f"moving to the next chain step immediately (no sleep).")
        _record_ledger_event(session_id, "reroute")
        return ("next-step", user_content, accumulated_text, same_step_shrinks,
                same_step_rate_limit_waits, same_step_rate_limit_elapsed, max_tokens)
    if _bucket == ErrorBucket.MALFORMED_REQUEST:
        # Our own payload is wrong. Never retry unchanged -- retrying
        # (same step, next step, or after a wait) would just fail
        # identically. Log loudly and surface it to the caller as the
        # real bug it is.
        print(f"  [{agent_name}] {label} rejected the request as "
              f"malformed ({exc.__class__.__name__}) -- this is a bug "
              f"in the request itself, not a transient failure. "
              f"Not retrying; raising.")
        return ("raise", user_content, accumulated_text, same_step_shrinks,
                same_step_rate_limit_waits, same_step_rate_limit_elapsed, max_tokens)
    if _bucket == ErrorBucket.PERMANENT_AUTH:
        # Bad/revoked key -- no amount of retrying helps. 3e: this is now
        # the ONLY place in this branch that calls _set_cooldown() -- it
        # applies the long (6h) cooldown for a 401/403 (see
        # _retry_after_seconds()'s _PERMANENT_ERROR_STATUS_CODES check)
        # right where the decision to pull this key from rotation is
        # made, instead of unconditionally at the top of the except
        # block regardless of bucket.
        _set_cooldown(provider, key, exc)
        if not is_last:
            print(f"  [{agent_name}] {label} (key {key}) failed with a permanent "
                  f"auth error ({exc.__class__.__name__}) -- pulling it "
                  f"from rotation for this chain and falling back to "
                  f"next in chain...")
        return ("next-step", user_content, accumulated_text, same_step_shrinks,
                same_step_rate_limit_waits, same_step_rate_limit_elapsed, max_tokens)
    # ErrorBucket.TRANSIENT_NETWORK -- timeout/5xx/connection reset. 3e:
    # no longer cooled down here -- a single network blip doesn't mean
    # this account/key is bad, so standard backoff is just "move to the
    # next chain step now, this step gets tried again on its own merits
    # next time it comes up" rather than an explicit cooldown.
    if not is_last:
        print(f"  [{agent_name}] {label} failed ({exc.__class__.__name__}, "
              f"TRANSIENT_NETWORK), falling back to next in chain...")
    return ("next-step", user_content, accumulated_text, same_step_shrinks,
            same_step_rate_limit_waits, same_step_rate_limit_elapsed, max_tokens)


def _run_chain_step(chain: list, index: int, is_last: bool, provider: str, model: str, key,
                     label: str, system_prompt: str, user_content: str, accumulated_text: str,
                     continuations_used: int, allow_continuation: bool, agent_name: str,
                     session_id, tier, path, domain, call_fn,
                     max_tokens: "int | None" = None) -> "tuple[str, str, str, int, object]":
    """3f-5 -- the single shared per-step retry loop, replacing the two
    duplicated `while True:` blocks in generate_text() (the cloudflare
    and SDK-shaped branches). Wires together 3f-1..3f-4's helpers in the
    exact order both branches already used: pre-flight ledger gate
    (_ledger_gate(), 3f-1) -> traced call (_traced_generation()/
    _end_traced_generation(), unchanged since D1 patch 2) -> the one
    remaining per-branch difference (`call_fn`, see below) -> post-call
    bookkeeping (_record_ledger_bookkeeping(), 3f-2) -> finish_reason/
    continuation handling (_handle_finish_reason(), 3f-3) -> transient
    error dispatch (_handle_transient_error(), 3f-4).

    `call_fn` is a two-argument closure the caller builds right before
    calling this function, taking `(prompt_for_step, max_tokens)` and
    returning the same 4-tuple _call_step()/_call_cloudflare_step()
    already return -- (text, usage, finish_reason, headroom_headers),
    the 4-tuple contract from 3c's message. Everything else that differs
    between the two call sites (creds vs. client, json_mode) is already
    baked into the closure by the caller, so this function itself
    doesn't need to know which branch it's running for.

    Root-cause audit fix, Fix 5 (2026-08-27): `call_fn` took only
    `prompt_for_step` before this -- the caller baked its ORIGINAL
    max_tokens into the closure once, at chain-step-dispatch time, so
    every retry-in-place iteration of the while loop below sent the
    identical value no matter how many times
    _handle_transient_error()'s CONTEXT_LENGTH_EXCEEDED/RATE_LIMIT_WINDOW
    branches shrank it (see that function's own Fix 5 docstring for why
    that made an oversized-completion-budget 413 unrecoverable via
    retry). `call_fn` now takes the loop's current `max_tokens` as its
    second argument on every call, so a caller's closure can honor
    whatever this loop most recently shrank it to instead of the value
    it was built with -- see the cloudflare/SDK-shaped `_call_fn`
    definitions in _walk_chain_once() for the updated shape.

    `key` is whichever identifier this call site uses to key the
    ledger/cooldown (key_id for cloudflare, key_env for the SDK-shaped
    branch) -- unchanged from how 3f-1/3f-2/3f-4 already take it.

    `max_tokens` (Patch I.2 follow-up): the step's configured max_tokens
    ceiling, threaded straight through to _ledger_gate() AND `call_fn` on
    every iteration of the retry loop below -- see _ledger_gate()'s own
    docstring for why it matters there (only meaningful for a "neurons"
    gating-mode step). As of the Fix 5 change above, this parameter is
    now just the STARTING value for the loop's own local `max_tokens`,
    which _handle_transient_error() can shrink and hand back on a
    retry-in-place -- see that function's Fix 5 docstring.

    `same_step_shrinks` (Fix D2) is NOT a parameter here: unlike
    accumulated_text/continuations_used, it never needs to survive past
    a single chain step, so it's initialized fresh to 0 on every call to
    this function -- exactly matching the old `same_step_shrinks = 0`
    that used to sit just above each branch's `while True:` in
    generate_text(), which reset on every new `for i, step in
    enumerate(chain)` iteration.

    Returns (action, full_text, accumulated_text, continuations_used, last_exc):
      action == "return"    -- this step produced a complete answer.
                                Caller should `return full_text`
                                immediately, unchanged.
      action == "next-step" -- caller should reassign its own
                                accumulated_text/continuations_used loop
                                variables to the returned values, update
                                its own last_exc if the returned last_exc
                                isn't None, and let its `for` loop fall
                                through to the next chain step (this
                                function has already done the internal
                                `break` -- there's nothing left for the
                                caller to break out of). full_text is
                                unused/stale in this case.
    A bare `raise` inside the _TRANSIENT_ERRORS handler (MALFORMED_REQUEST
    only, per _handle_transient_error()) propagates straight out of this
    function -- the caller doesn't need a try/except of its own for that,
    same as before 3f-5.
    """
    last_exc = None
    same_step_shrinks = 0  # Fix D2: scoped to retries-in-place on THIS step only
    same_step_rate_limit_waits = 0  # Bug fix (2026-08-25): same scoping, for RATE_LIMIT_WINDOW
    same_step_rate_limit_elapsed = 0.0  # Bug fix (2026-08-25 part 2): total sleep time, same scoping
    same_step_ledger_waits = 0  # Bug fix (2026-08-27): same scoping, for the pre-flight ledger gate
    same_step_ledger_wait_elapsed = 0.0  # Bug fix (2026-08-27): total sleep time, same scoping
    while True:  # Fix D2: retry loop scoped to THIS step only
        prompt_for_step = (
            _continuation_prompt(user_content, accumulated_text)
            if accumulated_text else user_content
        )
        # Audit fix 2026-09-25: (a) hard-stop check -- an orphaned worker whose
        # HTTP request already timed out / was cancelled, or a run past its HARD
        # token ceiling, must stop here instead of spending more quota; (b) size
        # this call's completion budget from its ACTUAL prompt so input + output
        # fits the model's per-minute ceiling (root cause #1: the flat
        # `tpm - 1500` cap made every prompt over ~1,500 tokens unwinnable on
        # 8K-TPM Groq models).
        if session_id:
            from eo import run_guard
            run_guard.raise_if_stopped(session_id)
        _est_in_tokens = _estimate_tokens_for_call(system_prompt, prompt_for_step)
        _clamped_max_tokens = rate_ledger.clamp_max_output_tokens(
            provider, model, _est_in_tokens, max_tokens)
        if _clamped_max_tokens != max_tokens:
            print(f"  [{agent_name}] {label} max_tokens {max_tokens} -> "
                  f"{_clamped_max_tokens} (sized for ~{_est_in_tokens} input tokens "
                  f"under the model's per-minute ceiling)")
            max_tokens = _clamped_max_tokens
        try:
            _gate, _reservation_id, same_step_ledger_waits, same_step_ledger_wait_elapsed = _ledger_gate(
                chain, index, provider, key, model,
                system_prompt, prompt_for_step, label, agent_name,
                max_tokens=max_tokens, session_id=session_id,
                same_step_ledger_waits=same_step_ledger_waits,
                same_step_ledger_wait_elapsed=same_step_ledger_wait_elapsed)
        except _StepUnwinnableError as _unwinnable_exc:
            # Bug fix (2026-08-28): this step can never fit under its own
            # tpm ceiling no matter how long we wait, but that's only
            # fatal for the WHOLE call if there's no later chain step to
            # fall through to. Mirror the "reroute" gate action instead
            # of letting this escape past every remaining fallback --
            # same as _handle_transient_error() already does for other
            # unrecoverable-on-this-step-but-not-on-the-chain failures.
            if is_last:
                # Bug fix (2026-09): this WAS a bare `raise`, which
                # re-raises _StepUnwinnableError itself (a plain
                # RuntimeError subclass) straight out of generate_text()
                # -- it never reaches this function's own terminal
                # "raise ChainExhaustedError(...)" site below, because a
                # raised exception unwinds the call stack immediately
                # rather than falling through to later code. That let a
                # single unfundable step take down the entire task (see
                # eo/executor.py's _run_loop(): it only degrades
                # ChainExhaustedError gracefully and continues to
                # whatever doesn't depend on this role; every other
                # exception re-raises and kills the whole run). This is
                # exactly the "genuinely tried everything, nothing
                # worked" terminal case ChainExhaustedError exists for
                # (this WAS the last chain step, so there's truly nowhere
                # left to reroute to) -- raise that instead so the
                # existing per-role degrade-and-continue path actually
                # applies here too.
                raise ChainExhaustedError(
                    f"[{agent_name}] {label} cannot fit under its tpm ceiling no matter "
                    f"how long we wait, and no later chain step is available to reroute "
                    f"to. Last error: {_unwinnable_exc}"
                ) from _unwinnable_exc
            print(f"  [{agent_name}] {label} cannot fit under its tpm "
                  f"ceiling no matter how long we wait -- rerouting to "
                  f"the next chain step instead of failing the request.")
            last_exc = _unwinnable_exc
            _record_ledger_event(session_id, "reroute")
            break  # skip this step, fall through to the next chain step
        if _gate == "reroute":
            _record_ledger_event(session_id, "reroute")
            break  # skip this step, fall through to the next chain step
        if _gate == "waited-retry":
            _record_ledger_event(session_id, "wait")
            continue  # retry the SAME step now that we've waited
        try:
            # D1 patch 2 -- tracing wraps the real network call; it runs
            # exactly once regardless of whether tracing itself succeeds.
            _traced = _traced_generation(label, model, system_prompt, prompt_for_step,
                                          agent_name, session_id, tier, path, domain)
            # Cost-per-task + latency logging: timed strictly around the
            # real network call below (see _record_call_log()'s docstring
            # for why the pre-flight ledger-gate wait above is deliberately
            # excluded from this figure).
            _call_start = time.perf_counter()
            try:
                # Fix 5: pass the loop's current max_tokens (possibly
                # already shrunk by a previous retry-in-place iteration
                # below) rather than relying on whatever call_fn's
                # closure was originally built with.
                text, usage, finish_reason, headroom_headers = call_fn(prompt_for_step, max_tokens)
            except BaseException:
                _end_traced_generation(_traced, agent_name, label, None, None, None,
                                        exc_info=sys.exc_info())
                raise
            _call_elapsed_ms = (time.perf_counter() - _call_start) * 1000
            _end_traced_generation(_traced, agent_name, label, text, usage, finish_reason)
            _log_usage(provider, key, usage, session_id, tier, path, agent_name, domain=domain, model=model)
            _record_call_log(provider=provider, model=model, key_id=key, agent_name=agent_name,
                              session_id=session_id, tier=tier, path=path, domain=domain,
                              usage=usage, elapsed_ms=_call_elapsed_ms, finish_reason=finish_reason)
            _record_usage_ledger(provider=provider, model=model, agent_name=agent_name,
                                  session_id=session_id, usage=usage)   # NEW — S01
            _record_ledger_bookkeeping(provider, key, model, usage, headroom_headers,
                                        reservation_id=_reservation_id)
            # Diagnostic (2026-09-13, SGA Groq-latency audit): the two
            # numbers that were previously invisible inside a single
            # [TIMING] sga_attempt bucket (see api/task_runner.py) --
            # hidden reasoning-token spend and time actually slept
            # inside the pre-flight rate-limit gate for THIS step.
            # Split out here, per step, so a slow call can be attributed
            # to one cause or the other (or neither) instead of guessed
            # at from a single end-to-end wall-clock number. Cheap
            # (attribute lookups + one conditional print) and safe to
            # leave on permanently -- getattr() chains no-op to None on
            # any provider/response shape that doesn't have this usage
            # sub-field, so this never raises on gemini/mistral/cloudflare.
            _reasoning_tokens = getattr(
                getattr(usage, "completion_tokens_details", None),
                "reasoning_tokens", None,
            )
            if _reasoning_tokens or same_step_ledger_wait_elapsed:
                print(f"  [TIMING] {agent_name} {label}: "
                      f"reasoning_tokens={_reasoning_tokens or 0}, "
                      f"ledger_wait={same_step_ledger_wait_elapsed:.2f}s")
            full_text = accumulated_text + text
            _action, accumulated_text, continuations_used = _handle_finish_reason(
                accumulated_text, full_text, finish_reason, allow_continuation,
                continuations_used, is_last, label, agent_name)
            if _action == "next-step":
                break  # move on to next chain step (or fall through to
                # end-of-chain truncated-output handling, if is_last)
            return "return", full_text, accumulated_text, continuations_used, last_exc
        except _TRANSIENT_ERRORS as exc:
            # Phase 4: the call went out but never produced a usable
            # token count on this branch (that's what makes it land
            # here instead of the success path above) -- there's no
            # real figure to correct the reservation TO, so this is
            # treated the same as "never went out": a full rollback,
            # same call _decide_ledger_action()'s "reroute" case makes
            # for a step that was skipped before dispatch. Undercounting
            # here (some providers do consume tokens server-side even on
            # a request that ultimately errors) is the same fail-open
            # trade the rest of this module already makes -- the very
            # next successful call's provider-reported headers correct
            # the authoritative signal regardless.
            #
            # Patch I.2 follow-up: dispatched=False passed explicitly
            # now (previously implied by leaving actual_units at its
            # None default) -- see release_reservation()'s docstring for
            # why that inference broke "neurons" mode once a SUCCESSFUL
            # call could also legitimately reach this function with no
            # actual_units. This call site's own rollback intent hasn't
            # changed at all; it's just no longer ambiguous with that
            # other case.
            rate_ledger.release_reservation(_reservation_id, dispatched=False)
            last_exc = exc
            _record_ledger_event(session_id, "provider_failure")
            try:
                (_action, user_content, accumulated_text, same_step_shrinks,
                 same_step_rate_limit_waits, same_step_rate_limit_elapsed, max_tokens) = \
                    _handle_transient_error(
                        exc, provider, key, model, chain, index, is_last, label,
                        agent_name, system_prompt, prompt_for_step, user_content,
                        accumulated_text, same_step_shrinks, session_id=session_id,
                        same_step_rate_limit_waits=same_step_rate_limit_waits,
                        same_step_rate_limit_elapsed=same_step_rate_limit_elapsed,
                        max_tokens=max_tokens)
            except PauseRequestedMidRetry:
                # NEW — Patch 7: bubble this up as a distinct signal so
                # eo/executor.py can snapshot mid-role instead of only at
                # a role boundary. Re-raising rather than swallowing here,
                # since generate_text()/_run_chain_step() itself has no
                # snapshot/resume state to save -- only _run_loop does.
                raise
            if _action == "raise":
                raise
            if _action == "retry-in-place":
                continue  # retry the SAME step now
            break  # move on to next chain step (or fall off the end, if is_last)
        except Exception as _hard_exc:
            # Bug fix (2026-09): a genuinely non-transient provider error
            # (not in _TRANSIENT_ERRORS -- e.g. _call_cloudflare_step()'s
            # own real-4xx re-raise, documented there as "a real bug,
            # don't mask it") falls through every branch above uncaught,
            # so it escaped this function entirely as a raw, unclassified
            # exception -- skipping both the reroute-to-next-provider
            # logic just above AND this function's own intended terminal
            # "raise ChainExhaustedError(...)" site (a raised exception
            # unwinds the stack immediately; it never falls through to
            # that later code). eo/executor.py's per-role catch only
            # degrades ChainExhaustedError gracefully, so this was taking
            # down the entire task over one provider's hard failure on
            # one step. Preserve the "don't mask it" intent -- this is
            # NOT retried or rerouted here, same as before -- but once
            # there's genuinely no later chain step left to try, surface
            # it as the same terminal "chain exhausted" outcome every
            # other unrecoverable-on-this-step case already produces, so
            # only this one role degrades instead of the whole run.
            if is_last:
                raise ChainExhaustedError(
                    f"[{agent_name}] {label} failed with a non-retryable error and no "
                    f"later chain step is available to reroute to. Last error: {_hard_exc}"
                ) from _hard_exc
            raise
    return "next-step", "", accumulated_text, continuations_used, last_exc


def _walk_chain_once(system_prompt: str, user_content: str, chain: list, agent_name: str,
                      session_id, tier, path, domain, allow_continuation: bool) -> "tuple[str, str, str, int, object, set]":
    """Phase 9b -- one full pass over `chain`, exactly the loop body
    generate_text() always ran directly (unchanged in substance; this
    is a pure extraction). Pulled out so generate_text() can run it a
    second time -- via _chain_exhaustion_wait()'s "worth one more pass"
    verdict -- without duplicating ~130 lines of per-step dispatch, same
    "extract the shared loop, wire it from the caller" seam 3f-5 already
    used for _run_chain_step().

    Returns (action, full_text, accumulated_text, continuations_used,
    last_exc, step_buckets):
      action == "return"    -- full_text is a finished answer; caller
                                should return it as-is, unchanged from
                                generate_text()'s old inline behavior.
      action == "exhausted" -- every step in `chain` was either tried
                                and failed, or skipped pre-dispatch
                                (missing creds/cooling down), and none
                                produced output this pass. full_text is
                                unused/stale in this case; accumulated_text
                                may still hold Fix C partial output --
                                the caller decides what to do with that,
                                same as before this extraction.

    `step_buckets` -- the set of ErrorBucket values classify_error()
    returned for every step whose call actually raised during this pass.
    A step skipped before dispatch (missing creds, active cooldown)
    never raises, so it contributes nothing here -- see
    _chain_exhaustion_wait()'s docstring, which this feeds.
    """
    last_exc = None
    accumulated_text = ""   # Fix C: partial output carried across a
    # "length" truncation handoff. Empty string means "nothing generated
    # yet" -- distinct from a step that legitimately returns "".
    continuations_used = 0
    step_buckets = set()
    _original_user_content = user_content  # Bug fix (2026-08-16), see below

    for i, step in enumerate(chain):
        step = _step_with_effort(step, session_id)  # PV-08: effort from the run mode (a copy)
        step = _step_with_key_hint(step)  # PV-10 interim: a cleared hint gets the pool's primary key
        provider = step["provider"]
        model = step["model"]
        is_last = i == len(chain) - 1
        # Bug fix (2026-08-16): Fix D2's same_step_shrinks loop below
        # reassigns the shared `user_content` variable in place. That's
        # correct WITHIN one step's retry loop, but this is a plain
        # function-local variable shared across the whole `for` loop --
        # nothing previously reset it between chain steps, so a 413 on
        # step 1 silently handed every later fallback provider the
        # ALREADY-shrunk prompt too, compounding data loss across
        # providers instead of giving each one a fresh full attempt.
        # Resetting here scopes a shrink strictly to retries-in-place on
        # THIS step, matching what same_step_shrinks' own name implies.
        user_content = _original_user_content
        # Fix D2 (reliability guide, §3 "Fix D2" -- retry-in-place for a
        # too-large request): the first cut of Fix D only ever handed a
        # shrunk prompt to the *next* chain step. That's fine when there
        # IS a next step, but the traceback that motivated this fix hit
        # the 413 on the chain's LAST step -- back then `if is_last:
        # break` fired before Fix D's shrink logic ever ran, so the
        # request was never actually retried smaller; generate_text()
        # just gave up immediately with the same 413 as last_exc, even
        # though this exact provider/model would likely have accepted
        # the very same request at a smaller size. same_step_shrinks
        # lets a too-large request be retried against the SAME step,
        # shrunk each time from that step's own stated Limit/Requested
        # figures, before falling through to "next step" (or giving up,
        # on the last step) logic. 3f-5: same_step_shrinks itself is no
        # longer initialized here -- it moved inside _run_chain_step(),
        # which is called fresh once per chain step below and so resets
        # it to 0 on every call, same as this loop used to do by hand.

        if provider == "cloudflare":
            account_id_env = step["account_id_env"]
            token_env = step["token_env"]
            creds = _get_cloudflare_creds(account_id_env, token_env)
            if creds is None:
                print(f"  [{agent_name}] cloudflare:{model} skipped — "
                      f"{account_id_env}/{token_env} not set.")
                continue
            key_id = account_id_env  # what identifies this "account" in the usage dashboard
            label = f"cloudflare:{model}"
            if _is_cooling_down(provider, key_id, model):
                print(f"  [{agent_name}] {label} skipped — still cooling down "
                      f"(see cooldown_until:{provider}:{key_id}).")
                continue
            json_mode = step.get("json_mode", False)
            _max_tok = _max_tokens_for(provider, model, step)  # Root Cause A fix

            # Fix 5 (2026-08-27): _call_fn now takes max_tokens as its
            # second positional argument -- _run_chain_step()'s retry
            # loop passes its own current value (which may have been
            # shrunk by _handle_transient_error() on a prior retry-in-
            # place) on every call, instead of this closure always using
            # the _mt it was originally built with. _mt is kept as the
            # default so a caller that doesn't have an override handy
            # still gets the original resolved ceiling.
            def _call_fn(prompt_for_step, _max_tokens=None, _creds=creds, _model=model, _jm=json_mode, _mt=_max_tok):
                return _call_cloudflare_step(_creds, _model, system_prompt, prompt_for_step,
                                              json_mode=_jm,
                                              max_tokens=_max_tokens if _max_tokens is not None else _mt)

            # 3f-5 -- the whole retry loop (pre-flight gate -> traced call
            # -> dispatch -> bookkeeping -> finish_reason handling ->
            # exception dispatch) now lives in the single shared
            # _run_chain_step(), also called from the SDK-shaped branch
            # below. This branch differs only in `key_id` vs. `key_env`
            # and in `_call_fn` (which wraps _call_cloudflare_step() vs.
            # _call_step()) -- see that function's docstring.
            _action, full_text, accumulated_text, continuations_used, _step_exc = \
                _run_chain_step(chain, i, is_last, provider, model, key_id, label,
                                 system_prompt, user_content, accumulated_text,
                                 continuations_used, allow_continuation, agent_name,
                                 session_id, tier, path, domain, _call_fn,
                                 max_tokens=_max_tok)  # Patch I.2 follow-up: real neurons-mode gating
            if _step_exc is not None:
                last_exc = _step_exc
                step_buckets.add(classify_error(_step_exc))  # Phase 9b
            if _action == "return":
                return "return", full_text, accumulated_text, continuations_used, last_exc, step_buckets
            continue

        key_env = step["key_env"]
        timeout = step.get("timeout")
        getter = {
            "groq": _get_groq,
            "mistral": _get_mistral, "gemini": _get_gemini,
            "huggingface": _get_huggingface,
            "openrouter": _get_openrouter,  # OR-1a
            "anthropic": _get_anthropic,  # PV-02
        }.get(provider)
        if getter is None:
            raise ValueError(f"[{agent_name}] Unknown provider '{provider}' in chain.")

        label = f"{provider}:{model}"
        if _is_cooling_down(provider, key_env, model):
            print(f"  [{agent_name}] {label} skipped — still cooling down "
                  f"(see cooldown_until:{provider}:{key_env}).")
            continue

        client = getter(key_env, timeout)
        if client is None:
            print(f"  [{agent_name}] {provider}:{model} skipped — {key_env} not set.")
            continue

        _max_tok = _max_tokens_for(provider, model, step)  # Root Cause A fix

        # Fix 5 (2026-08-27): same _max_tokens override shape as the
        # cloudflare branch's _call_fn above -- see that closure's own
        # comment for why. The _EmptyReasoningBudgetError retry below
        # still multiplies off of whatever ceiling was ACTUALLY used for
        # the failed call (active_mt), not the closure's original _mt --
        # if a prior shrink already lowered the effective budget, "4x
        # the ceiling that just produced an empty response" should scale
        # from that shrunk value, not silently discard the shrink and
        # jump back to 4x the pre-shrink number.
        # PV-02: an Anthropic step goes to its own native function (the
        # OpenAI-shaped _call_step() cannot send what Haiku 5.5 needs and
        # would send what it rejects). Effort and json_mode come from the
        # step; the empty-text-after-thinking retry below applies to it too,
        # capped at the model's real output limit.
        _anthropic_effort_for_step = _anthropic_effort(step)
        _anthropic_json_mode = bool(step.get("json_mode", False))
        # PV-08: the same resolved effort for the OpenAI-shaped providers
        # (Groq gpt-oss, Gemini); None for a step outside the effort scheme.
        _openai_effort = _valid_step_effort(step, provider)

        def _call_fn(prompt_for_step, _max_tokens=None, _client=client, _model=model, _mt=_max_tok, _provider=provider,
                     _effort=_openai_effort):
            active_mt = _max_tokens if _max_tokens is not None else _mt
            if _provider == "anthropic":
                try:
                    return _call_anthropic_step(_client, _model, system_prompt, prompt_for_step,
                                                max_tokens=active_mt,
                                                effort=_anthropic_effort_for_step,
                                                json_mode=_anthropic_json_mode)
                except _EmptyReasoningBudgetError:
                    _retry_mt = active_mt * 4
                    _cap = _catalog_max_output_tokens(_provider, _model)
                    if _cap:
                        _retry_mt = min(_retry_mt, _cap)
                    print(f"  [{agent_name}] {label} returned empty text "
                          f"(thinking used the whole budget) — retrying once with "
                          f"max_tokens={_retry_mt} instead of {active_mt}.")
                    return _call_anthropic_step(_client, _model, system_prompt, prompt_for_step,
                                                max_tokens=_retry_mt,
                                                effort=_anthropic_effort_for_step,
                                                json_mode=_anthropic_json_mode)
            try:
                return _call_step(_client, _model, system_prompt, prompt_for_step,
                                   max_tokens=active_mt, provider=_provider,
                                   reasoning_effort=_effort)
            except _EmptyReasoningBudgetError as _empty_exc:
                # OR-1c: whole budget went to hidden reasoning, nothing left
                # for visible output, even with reasoning={"exclude": True}
                # sent. Retry this SAME step once with a much larger budget
                # rather than letting an empty string reach the caller as if
                # it were a real (if unhelpful) answer. 4x is a starting
                # point, not a tuned constant -- revisit if this fires often
                # enough in practice to be worth reading real reasoning_tokens
                # counts off of _empty_exc.usage and sizing off that instead.
                print(f"  [{agent_name}] {label} returned empty text "
                      f"(reasoning burned the budget) — retrying once with "
                      f"max_tokens={active_mt * 4} instead of {active_mt}.")
                return _call_step(_client, _model, system_prompt, prompt_for_step,
                                   max_tokens=active_mt * 4, provider=_provider,
                                   reasoning_effort=_effort)

        # 3f-5 -- same shared _run_chain_step() as the cloudflare branch
        # above; this branch differs only in `key_env` vs. `key_id` and
        # in `_call_fn` (which wraps _call_step() vs.
        # _call_cloudflare_step()) -- see that function's docstring.
        _action, full_text, accumulated_text, continuations_used, _step_exc = \
            _run_chain_step(chain, i, is_last, provider, model, key_env, label,
                             system_prompt, user_content, accumulated_text,
                             continuations_used, allow_continuation, agent_name,
                             session_id, tier, path, domain, _call_fn,
                             max_tokens=_max_tok)  # Patch I.2 follow-up: real neurons-mode gating
        if _step_exc is not None:
            last_exc = _step_exc
            step_buckets.add(classify_error(_step_exc))  # Phase 9b
        if _action == "return":
            return "return", full_text, accumulated_text, continuations_used, last_exc, step_buckets

    return "exhausted", "", accumulated_text, continuations_used, last_exc, step_buckets


def generate_text(system_prompt: str, user_content: str, chain: list, agent_name: str = "Agent",
                   session_id: str = None, tier: int = None, path: str = None,
                   domain: str = None, allow_continuation: bool = True) -> str:
    """
    Walks `chain` in order. Each step is a dict. For groq/mistral/gemini:
        {"provider": "groq"|"mistral"|"gemini", "model": "...", "key_env": "..."}
    For cloudflare:
        {"provider": "cloudflare", "model": "...", "account_id_env": "...", "token_env": "..."}

    Moves to the next step only on a transient provider error (rate limit,
    5xx, timeout). Raises immediately on anything else (bad prompt, auth
    error unrelated to rate limiting, etc.) so real bugs don't get masked
    as "well, try the next provider."

    session_id/tier/path (Stage 6, Part 6.7; Part 27 §1): if given, logs
    this call's token usage to Upstash and fires a usage_update event so
    a connected frontend can render the quota dashboard live. Leaving
    session_id unset keeps this function's return value and behavior
    identical to before Stage 6 step 6 -- emit_event's own no-op-on-None
    handles the rest, same pattern as executor.py's session_id plumbing.

    `tier` (int, 0-3) and `path` (str, "instant"/"direct"/"fixed"/
    "adaptive") are two distinct labels, not two names for the same
    thing -- see this function's own module docstring update / Part 27
    §1's audit. Pass whichever one your call site actually has; both are
    forwarded to log_usage() and included in the usage_update payload.
    Passing `path=` here used to raise TypeError (reviewer.py/
    fixer_pool.py were already calling it this way) -- that's the bug
    this parameter addition fixes.

    `domain` (Part 2 §2.6, optional): the classification domain this call
    belongs to (e.g. "coding", "simulate" -- eo/executor.py's dispatch
    already has this as decision.get("domain")). Purely forwarded to
    log_usage() for the per-project/per-section usage breakdown; omitting
    it costs nothing and changes no other behavior. workspace_id is never
    a parameter here -- log_usage() derives it from session_id on its
    own, so existing call sites that already pass session_id don't need
    any change to get workspace-level attribution; only call sites that
    want domain-level attribution too need to add `domain=...`.

    Fix C (reliability guide, §3 "Fix C", item 1 -- truncation handoff):
    if a step's response comes back with finish_reason == "length" (the
    provider stopped because it hit max_tokens, not because it errored),
    that partial text is real output, not a failure. Rather than either
    returning a silently-truncated answer or discarding it and retrying
    from scratch, this walks to the next step in the chain with a
    continuation prompt (see _continuation_prompt() above) built from
    the partial text, and stitches the pieces together. This is capped
    at _MAX_CONTINUATIONS additional hops so a short max_tokens setting
    can't eat the whole fallback chain that Fix A built for account/
    provider failures. If the chain runs out (or the cap is hit) while
    still truncated, the accumulated partial text is returned as-is --
    still strictly better than the pre-Fix-C behavior, which threw it
    away on any subsequent failure.

    Raises RuntimeError if every step in the chain is exhausted or unusable
    (e.g. missing API key/credentials) AND no partial output was ever
    produced. If at least one step produced partial (truncated) output
    before the chain ran out, that partial text is returned instead of
    raising -- see Fix C note above.

    `allow_continuation` (default True, preserves prior behavior): set
    this False for single-shot structured-output calls (e.g. a "respond
    with ONLY JSON" classifier) where Fix C's continuation prompt is the
    wrong tool. Fix C's "continue exactly where the partial answer left
    off" instruction is written for prose/code -- a reasoning model
    (e.g. groq's qwen/qwen3.6-27b) that gets truncated mid-<think> and is
    then told to "continue seamlessly" will just finish its train of
    thought and stop, never emitting the JSON it was originally asked
    for. _strip_fences() then strips the now-closed, empty <think> block,
    leaving "" for json.loads() to choke on with "Expecting value: line 1
    column 1 (char 0)". With allow_continuation=False, a "length"
    truncation is treated the same as a transient error: the partial
    text is discarded and the *original* prompt (not a continuation
    prompt) is retried fresh, with a full token budget, on the next chain
    step -- rather than being spliced together.

    Phase 9b: if the chain runs all the way out with nothing returned and
    nothing salvaged by Fix C, this no longer raises immediately -- see
    _chain_exhaustion_wait(). When every step's failure this pass was
    RATE_LIMIT_WINDOW, it waits once (bounded by
    _EXHAUSTIVE_WAIT_CAP_SECONDS) and re-walks the whole chain exactly
    once more before raising. Any other outcome (including a mix of
    failure reasons) raises immediately, same as before this phase.
    """
    _action, full_text, accumulated_text, continuations_used, last_exc, step_buckets = \
        _walk_chain_once(system_prompt, user_content, chain, agent_name,
                          session_id, tier, path, domain, allow_continuation)
    if _action == "return":
        return full_text

    if accumulated_text:
        # Fix C: the chain ran out (or hit _MAX_CONTINUATIONS) while a
        # prior step's output was still truncated -- that text was
        # genuinely generated and paid for, so hand it back instead of
        # raising and losing it. It may still be an incomplete answer;
        # callers that care can inspect for an unnatural cutoff the same
        # way they'd notice any other truncated response.
        print(f"  [{agent_name}] chain exhausted while still truncated -- "
              f"returning {len(accumulated_text)} chars of partial output "
              f"instead of discarding it.")
        return accumulated_text

    # Phase 9b: every step in this pass failed outright and Fix C had
    # nothing to salvage. Before giving up, ask _chain_exhaustion_wait()
    # whether every failure this pass was RATE_LIMIT_WINDOW (worth one
    # bounded wait-and-recheck of the whole chain) or something a wait
    # can't fix (PERMANENT_AUTH mixed in, or any other/empty mix) -- in
    # which case it returns False immediately and behavior is unchanged
    # from before this phase.
    _estimated_tokens = _estimate_tokens_for_call(system_prompt, user_content)
    if _chain_exhaustion_wait(chain, _estimated_tokens, step_buckets, session_id=session_id):   # CHANGED — Patch 7
        _action, full_text, accumulated_text, continuations_used, last_exc, step_buckets = \
            _walk_chain_once(system_prompt, user_content, chain, agent_name,
                              session_id, tier, path, domain, allow_continuation)
        if _action == "return":
            return full_text
        if accumulated_text:
            print(f"  [{agent_name}] chain exhausted while still truncated -- "
                  f"returning {len(accumulated_text)} chars of partial output "
                  f"instead of discarding it.")
            return accumulated_text

    # Phase 6a: this is the genuine "tried everything, nothing worked"
    # terminal case -- ChainExhaustedError, not a bare RuntimeError, so
    # eo/executor.py's role-level catch (Phase 6b) can degrade this
    # specific outcome gracefully without also swallowing the other
    # bare-RuntimeError sites below in stream_completion(), which stay
    # RuntimeError on purpose (see their own comments).
    raise ChainExhaustedError(
        f"[{agent_name}] All providers in fallback chain exhausted or unavailable. "
        f"Last error: {last_exc}"
    )


async def _walk_chain_once_stream(system_prompt: str, user_content: str, chain: list,
                                   agent_name: str, session_id, tier, path, domain,
                                   outcome: dict):
    """Phase 9c -- streaming twin of _walk_chain_once() (9b): one full
    pass over `chain`, exactly the loop body stream_completion() always
    ran directly (unchanged in substance; this is a pure extraction).

    Unlike _walk_chain_once(), this is an async GENERATOR -- it yields
    chunks straight through to the caller as they arrive, same as
    stream_completion() always did directly. Python doesn't allow
    `return <value>` inside an async generator, so there's no
    return-tuple contract to mirror 9b's; instead the caller passes a
    mutable `outcome` dict that this function fills in before it stops
    yielding:
      outcome["exhausted"]     -- False if some step produced real
                                   output this pass (the generator ended
                                   via the same `return` the "done"
                                   branch always used); True if every
                                   step in `chain` was tried (or skipped
                                   pre-dispatch) and none produced any
                                   streamed output this pass.
      outcome["last_exc"]      -- same bookkeeping generate_text() keeps.
      outcome["step_buckets"]  -- the set of ErrorBucket values
                                   classify_error() returned for every
                                   step whose call actually raised AND
                                   fell through to "next step" this pass
                                   (mirrors _walk_chain_once()'s
                                   step_buckets exactly -- see
                                   _chain_exhaustion_wait()'s docstring,
                                   which this feeds).
    A mid-stream failure (RuntimeError, raised once `started` is already
    True) or a non-transient pre-chunk failure (RuntimeError, nothing
    classified) still propagates straight out of this generator via
    `raise`, exactly as before this extraction -- neither one reaches
    `outcome` at all, same as generate_text()'s MALFORMED_REQUEST bare
    `raise` never reaching _walk_chain_once()'s step_buckets.

    Docstring below is stream_completion()'s original, describing the
    per-step behavior this function now runs -- see stream_completion()
    itself for the public contract (including the Phase 9c addendum).

    SCOPE -- read before wiring another chain into this:

    1. OpenAI-SDK-shaped providers only (groq/mistral/gemini/
       huggingface). Cloudflare Workers AI's step shape is a plain,
       non-streaming REST call (_call_cloudflare_step) -- a cloudflare
       step in `chain` is skipped here with a log line, same pattern
       _call_step()'s callers use for a missing key_env, not attempted
       as a hard error. output_organizer.CHAIN never includes
       cloudflare, so this doesn't block CO5 itself; a future caller
       that DOES need Cloudflare in its chain will silently lose that
       fallback step here until someone adds SSE support to the REST
       path.

    2. Fix A (fallback-on-transient-error) only applies BEFORE the
       first chunk of a given step has been yielded to the caller.
       Once one chunk has gone out, the caller (the SSE endpoint,
       ultimately the browser) has already started rendering partial
       text -- silently restarting the same answer on a different
       provider at that point would mean either duplicating or
       discarding visible text, so this stops and raises instead.
       generate_text()'s "retry the same logical answer on a later
       step" semantics only make sense before anything has been shown.

    3. Fix C (truncation-continuation-handoff) is NOT implemented here.
       generate_text() handles finish_reason == "length" by re-prompting
       the next chain step with a continuation prompt and stitching the
       text together server-side before the caller ever sees it -- doing
       that mid-stream means the caller would see a pause/gap while a
       second provider is prompted, which is a real UX decision, not a
       one-line port of Fix C's non-streaming version. Left as an
       explicit gap for a later patch; finish_reason is still checked
       and logged if a step ends "length" so the gap is visible in logs
       rather than silently dropped.

    4. stream_options={"include_usage": True} is an OpenAI-API
       convention for getting a final usage-only chunk out of a
       streamed response. Passed here so _log_usage() still gets real
       numbers instead of silently logging nothing for every streamed
       call -- confirmed accepted by the `openai` SDK (mistral/gemini/
       huggingface steps go through that client). NOT independently
       confirmed against the `groq` SDK's own stream
       kwargs as of this patch -- it's OpenAI-compatible but that
       specific kwarg needs checking against its current SDK
       version before relying on usage numbers for that
       provider; if the kwarg is rejected, the call fails BEFORE
       yielding a chunk, so it falls through to the next chain step
       via the normal Fix-A path rather than breaking the stream.
       _probe_usage_shape() (just above _MAX_CONTINUATIONS below) logs
       a loud [USAGE-PROBE][...] line for every groq streamed
       step so this can be spot-checked from real logs once live keys
       are running, instead of a shape mismatch silently degrading to
       tokens=None inside _log_usage() with nothing to grep for.

    5b. D1 patch 2 part B -- tracing. One Langfuse generation span per
       chain step attempt (not per chunk): opened via _traced_generation()
       right after this step's client is resolved, kept open across the
       whole token-by-token stream, and closed exactly once via
       _end_traced_generation() -- either in the "done" branch with the
       full accumulated text + real usage_details (usage only exists once
       the trailing usage-only chunk lands, see point 4), or in the
       "error" branch with exc_info set, whether that error is about to
       raise mid-stream or just fall through to the next chain step. A
       tracing failure inside either helper is caught and logged there,
       same non-fatal posture as generate_text()'s spans -- it never skips
       or double-fires the real provider call, and never blocks a chunk
       from reaching the caller.

    5. Every provider client here is the same *synchronous* SDK client
       generate_text() uses -- there is no separate async SDK wired up
       anywhere in this module. To make this a real async generator
       (so FastAPI's StreamingResponse doesn't block the event loop for
       other in-flight requests during a long synthesis stream), the
       blocking iteration over the SDK's stream object runs in a worker
       thread via asyncio.to_thread, and chunks are handed back across
       an asyncio.Queue.

    6. OR-1c-stream (reliability_overhaul_plan.md): same empty-output
       risk _call_step() documents for generate_text() applies here too
       -- an "openrouter" step can land on a reasoning model that burns
       the entire max_tokens budget on hidden reasoning tokens and never
       emits a single content delta, ending finish_reason == "length"
       having yielded nothing. `extra_body={"reasoning": {"exclude":
       True}}` is sent for openrouter steps (mirrors _call_step()) to
       suppress that spend in the first place. If it still happens
       anyway (`started` is False when the "done" event arrives, same
       provider, same finish_reason), this falls through to the NEXT
       chain step rather than the retry-with-larger-budget
       generate_text() does -- deliberately simpler: retrying the SAME
       step here would mean either restructuring this generator into a
       nested retry loop or duplicating the whole _run_stream_sync/
       consumer-loop pair, and per point 2 above this codebase already
       only allows step-level fallback (not in-place retry) before the
       first chunk goes out, so falling through is consistent with the
       function's existing Fix-A scope rather than a new retry pattern
       bolted on for one provider.

    Yields: str delta-text chunks only (not raw SSE payloads/JSON --
    api/routes/tasks.py's endpoint layer, CO5 step 3, is what wraps each
    chunk in its own `data: {...}` envelope).

    Raises RuntimeError if every attempted step fails before yielding
    anything, mirroring generate_text()'s all-exhausted failure mode.
    Raises mid-stream (see point 2) if a step fails after it already
    yielded real text -- callers should treat that as "the answer the
    user is already seeing stopped early," not as a clean failure they
    can silently retry.
    """
    loop = asyncio.get_event_loop()
    last_exc = None
    step_buckets = set()  # Phase 9c

    for i, step in enumerate(chain):
        step = _step_with_effort(step, session_id)  # PV-08: effort from the run mode (a copy)
        step = _step_with_key_hint(step)  # PV-10 interim: a cleared hint gets the pool's primary key
        provider = step["provider"]
        model = step["model"]

        if provider == "cloudflare":
            print(f"  [{agent_name}] cloudflare:{model} skipped in stream_completion — "
                  f"Cloudflare's REST path doesn't support streaming yet (see docstring).")
            continue

        key_env = step["key_env"]
        timeout = step.get("timeout")
        getter = {
            "groq": _get_groq,
            "mistral": _get_mistral, "gemini": _get_gemini,
            "huggingface": _get_huggingface,
            "openrouter": _get_openrouter,  # OR-1c-stream
            "anthropic": _get_anthropic,  # PV-02
        }.get(provider)
        if getter is None:
            raise ValueError(f"[{agent_name}] Unknown provider '{provider}' in chain.")

        label = f"{provider}:{model}"
        if _is_cooling_down(provider, key_env, model):
            print(f"  [{agent_name}] {label} skipped — still cooling down "
                  f"(see cooldown_until:{provider}:{key_env}).")
            continue

        client = getter(key_env, timeout)
        if client is None:
            print(f"  [{agent_name}] {provider}:{model} skipped — {key_env} not set.")
            continue

        # D1 patch 2 part B -- same traced-call pattern as generate_text()'s
        # two branches (see _traced_generation()/_end_traced_generation()
        # docstrings), adapted for streaming: the span opens here, before
        # the first chunk, and stays open for the life of this step's
        # attempt -- it's closed exactly once below, either in the "done"
        # branch (success) or the "error" branch (failure), never both and
        # never left dangling on a `continue`/`break` to the next chain step.
        _traced = _traced_generation(label, model, system_prompt, user_content,
                                      agent_name, session_id, tier, path, domain)
        _stream_text_parts = []  # accumulates chunks so the span gets the full output, not just the last delta

        chunk_queue: asyncio.Queue = asyncio.Queue()

        def _run_stream_sync(client=client, model=model, provider=provider):
            """Runs in a worker thread (blocking SDK iteration). Pushes
            ("chunk", text) / ("done", (usage, finish_reason)) /
            ("error", exc) onto chunk_queue via call_soon_threadsafe so
            the async side above can await it safely."""
            # Root Cause A fix: same _max_tokens_for() budget resolution
            # generate_text() now uses -- this streaming path had the
            # identical "max_tokens never set" gap.
            _stream_max_tokens = _max_tokens_for(provider, model, step)
            if provider == "anthropic":
                # PV-02: native Anthropic stream (messages.stream()); same
                # queue protocol as the OpenAI-shaped path below, same two
                # error branches. usage comes from the final message, so no
                # stream_options / TypeError fallback is needed here.
                try:
                    _a_usage, _a_finish = _stream_anthropic_step(
                        client, model, system_prompt, user_content, _stream_max_tokens,
                        _anthropic_effort(step), bool(step.get("json_mode", False)),
                        lambda _delta: loop.call_soon_threadsafe(
                            chunk_queue.put_nowait, ("chunk", _delta)))
                    loop.call_soon_threadsafe(chunk_queue.put_nowait, ("done", (_a_usage, _a_finish)))
                except _TRANSIENT_ERRORS as exc:
                    loop.call_soon_threadsafe(chunk_queue.put_nowait, ("error", exc))
                except Exception as exc:
                    loop.call_soon_threadsafe(chunk_queue.put_nowait, ("error", exc))
                return
            # OR-1c-stream: see docstring point 6 -- suppress reasoning-
            # token spend for openrouter steps the same way _call_step()
            # does for the non-streaming path. `create_kwargs` built once
            # so both the with-stream_options and without-stream_options
            # attempts below stay in sync rather than drifting if only one
            # gets this added later.
            create_kwargs = dict(
                model=model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_content},
                ],
                max_tokens=_stream_max_tokens,
                stream=True,
            )
            if provider == "openrouter":
                create_kwargs["extra_body"] = {"reasoning": {"exclude": True}}
            # PV-08: a resolved effort (Groq gpt-oss, Gemini) goes out on the
            # streaming path too; {} for a step outside the effort scheme.
            create_kwargs.update(_openai_shaped_effort_kwargs(
                provider, model, _valid_step_effort(step, provider)))
            try:
                try:
                    response_stream = client.chat.completions.create(
                        **create_kwargs,
                        stream_options={"include_usage": True},
                    )
                except TypeError:
                    # See point 4 -- some SDK versions may reject
                    # stream_options. Retry once without it rather than
                    # losing the whole step over a usage-tracking extra;
                    # usage will just be None for this call in that case.
                    response_stream = client.chat.completions.create(**create_kwargs)
                usage = None
                finish_reason = None
                for event in response_stream:
                    if not event.choices:
                        # Usage-only trailing chunk (stream_options path).
                        usage = getattr(event, "usage", None) or usage
                        continue
                    choice = event.choices[0]
                    fr = getattr(choice, "finish_reason", None)
                    if fr:
                        finish_reason = fr
                    text = getattr(choice.delta, "content", None)
                    if text:
                        loop.call_soon_threadsafe(chunk_queue.put_nowait, ("chunk", text))
                loop.call_soon_threadsafe(chunk_queue.put_nowait, ("done", (usage, finish_reason)))
            except _TRANSIENT_ERRORS as exc:
                loop.call_soon_threadsafe(chunk_queue.put_nowait, ("error", exc))
            except Exception as exc:
                # Non-transient (prompt/parsing/auth-shape) error -- still
                # surfaced through the queue rather than left to hang it,
                # but NOT retried on the next chain step (matches
                # generate_text()'s "don't mask real bugs" rule).
                loop.call_soon_threadsafe(chunk_queue.put_nowait, ("error", exc))

        # Cost-per-task + latency logging: timed from just before the
        # streamed request is dispatched to the worker thread, to the
        # "done" event below -- the streaming twin of _run_chain_step()'s
        # _call_start/_call_elapsed_ms timing (see _record_call_log()'s
        # docstring for what this window does and doesn't include).
        _stream_call_start = time.perf_counter()
        stream_task = asyncio.ensure_future(asyncio.to_thread(_run_stream_sync))
        started = False

        while True:
            kind, payload = await chunk_queue.get()
            if kind == "chunk":
                started = True
                _stream_text_parts.append(payload)
                yield payload
            elif kind == "done":
                usage, finish_reason = payload
                _stream_elapsed_ms = (time.perf_counter() - _stream_call_start) * 1000
                # D1 patch 2 part B -- usage only exists once the trailing
                # usage-only SSE chunk lands (see docstring point 4), which
                # is exactly this "done" branch, so the span can only be
                # updated with real usage_details here -- never right after
                # the call returns, since at that point usage isn't known yet.
                _end_traced_generation(_traced, agent_name, label,
                                        "".join(_stream_text_parts), usage, finish_reason)
                _probe_usage_shape(provider, model, usage, agent_name)
                _log_usage(provider, key_env, usage, session_id, tier, path, agent_name,
                           domain=domain, model=model)
                _record_call_log(provider=provider, model=model, key_id=key_env, agent_name=agent_name,
                                  session_id=session_id, tier=tier, path=path, domain=domain,
                                  usage=usage, elapsed_ms=_stream_elapsed_ms, finish_reason=finish_reason)
                _record_usage_ledger(provider=provider, model=model, agent_name=agent_name,
                                      session_id=session_id, usage=usage)   # NEW — S01
                if finish_reason == "length":
                    print(f"  [{agent_name}] {label} truncated (finish_reason=length) "
                          f"mid-stream -- Fix C continuation is NOT implemented for "
                          f"streaming (see docstring point 3); stream ends here.")
                # OR-1c-stream (docstring point 6): nothing was ever
                # streamed AND the step stopped because it hit max_tokens
                # -- on openrouter specifically this means the whole
                # budget went to hidden reasoning tokens, same failure
                # _call_step() guards against for generate_text(). Since
                # no chunk has reached the caller yet, it's still safe to
                # fall through to the next chain step (Fix-A's own "before
                # first chunk" scope, see docstring point 2) instead of
                # ending the stream having yielded nothing at all.
                if provider in ("openrouter", "anthropic") and not started and finish_reason == "length":
                    print(f"  [{agent_name}] {label} yielded no output before "
                          f"exhausting its budget (reasoning-token burn) -- "
                          f"falling back to next in chain instead of ending "
                          f"the stream empty.")
                    await stream_task
                    break
                await stream_task
                outcome["exhausted"] = False  # Phase 9c
                return
            else:  # "error"
                last_exc = payload
                # D1 patch 2 part B -- close the span on every failure exit
                # from this step's attempt, whether it's about to raise
                # (mid-stream failure) or just fall through to the next
                # chain step (pre-first-chunk transient failure). Mirrors
                # generate_text()'s `except BaseException: _end_traced_generation(...,
                # exc_info=sys.exc_info()); raise` pattern -- text/usage/
                # finish_reason are ignored by _end_traced_generation
                # whenever exc_info is set, so None/None/None here is fine.
                _end_traced_generation(
                    _traced, agent_name, label, None, None, None,
                    exc_info=(type(last_exc), last_exc, last_exc.__traceback__),
                )
                await stream_task
                if started:
                    raise RuntimeError(
                        f"[{agent_name}] {label} failed mid-stream after partial output "
                        f"was already sent to the caller: {last_exc}"
                    ) from last_exc
                if isinstance(payload, _TRANSIENT_ERRORS):
                    _set_cooldown(provider, key_env, payload)  # Fix B
                    step_buckets.add(classify_error(payload))  # Phase 9c
                    print(f"  [{agent_name}] {label} failed before first chunk "
                          f"({payload.__class__.__name__}), falling back to next in chain...")
                    break
                # Non-transient and nothing streamed yet for this step --
                # still a real bug, don't mask it by falling through.
                raise RuntimeError(f"[{agent_name}] {label} failed: {last_exc}") from last_exc

    # Phase 9c: every step in `chain` was tried (or skipped pre-dispatch)
    # this pass and none produced any streamed output. Report back to
    # the caller instead of raising directly -- stream_completion()
    # decides whether _chain_exhaustion_wait() makes a second pass worth
    # running before it raises ChainExhaustedError (see that function's
    # own terminal raise, the streaming twin of generate_text()'s).
    outcome["exhausted"] = True
    outcome["last_exc"] = last_exc
    outcome["step_buckets"] = step_buckets


async def stream_completion(system_prompt: str, user_content: str, chain: list,
                             agent_name: str = "Agent", session_id: str = None,
                             tier=None, path=None, domain=None):
    """
    CO5 patch 2 -- streaming twin of generate_text() above. Built for
    agents/output_organizer.py's organize_final_answer_stream(), which
    imports this by name; see that function's docstring for the caller
    side of this contract. The actual per-step walk now lives in
    _walk_chain_once_stream() (Phase 9c extraction, mirroring 9b's
    _walk_chain_once()) -- see that function's docstring for the
    per-step SCOPE notes (Cloudflare skip, Fix-A/Fix-C boundaries,
    tracing, OR-1c-stream); this docstring covers this function's own
    public contract.

    Phase 9c: if the chain runs all the way out with nothing streamed,
    this no longer raises immediately -- see _chain_exhaustion_wait().
    When every step's failure this pass was RATE_LIMIT_WINDOW, it waits
    once (bounded by _EXHAUSTIVE_WAIT_CAP_SECONDS, run off the event
    loop via asyncio.to_thread since the wait itself is a blocking
    time.sleep()) and re-walks the whole chain exactly once more before
    raising. Any other outcome (including a mix of failure reasons)
    raises immediately, same as before this phase.

    Yields: str delta-text chunks only (not raw SSE payloads/JSON --
    api/routes/tasks.py's endpoint layer, CO5 step 3, is what wraps each
    chunk in its own `data: {...}` envelope).

    Raises RuntimeError if every attempted step fails before yielding
    anything, mirroring generate_text()'s all-exhausted failure mode.
    Raises mid-stream (see _walk_chain_once_stream()'s docstring point 2)
    if a step fails after it already yielded real text -- callers should
    treat that as "the answer the user is already seeing stopped early,"
    not as a clean failure they can silently retry.
    """
    outcome = {"exhausted": False, "last_exc": None, "step_buckets": set()}
    async for chunk in _walk_chain_once_stream(system_prompt, user_content, chain, agent_name,
                                                session_id, tier, path, domain, outcome):
        yield chunk
    if not outcome["exhausted"]:
        return

    # Phase 9c: same "worth one more pass" verdict 9b wires into
    # generate_text(), asked here before the streaming twin's terminal
    # raise. _chain_exhaustion_wait() does a blocking time.sleep()
    # internally, so it's run in a worker thread -- same "blocking work
    # off the event loop" pattern this module already uses for
    # _run_stream_sync() -- rather than stalling every other in-flight
    # request for up to _EXHAUSTIVE_WAIT_CAP_SECONDS.
    _estimated_tokens = _estimate_tokens_for_call(system_prompt, user_content)
    _worth_retry = await asyncio.to_thread(
        _chain_exhaustion_wait, chain, _estimated_tokens, outcome["step_buckets"])
    if _worth_retry:
        outcome2 = {"exhausted": False, "last_exc": None, "step_buckets": set()}
        async for chunk in _walk_chain_once_stream(system_prompt, user_content, chain, agent_name,
                                                    session_id, tier, path, domain, outcome2):
            yield chunk
        if not outcome2["exhausted"]:
            return
        last_exc = outcome2["last_exc"]
    else:
        last_exc = outcome["last_exc"]

    # Phase 6a: streaming twin of generate_text()'s sync-path terminal
    # raise above -- every provider tried, none produced any streamed
    # output. ChainExhaustedError on purpose (see that raise site's
    # comment); the two RuntimeErrors _walk_chain_once_stream() can
    # still raise directly (mid-stream failure after partial output, and
    # non-transient pre-chunk failure) are deliberately left as plain
    # RuntimeError, not converted, and never reach this function at all
    # -- they propagate straight through the `async for` loops above.
    raise ChainExhaustedError(
        f"[{agent_name}] All providers in fallback chain exhausted or unavailable "
        f"before any streamed output. Last error: {last_exc}"
    )


# HuggingFace Inference — sentence embeddings for Upstash Vector (DB4).
# Used by agents/memory_search.py (cyclemem embeddings), eo/semantic_cache.py
# (Part 4 step 4, task-similarity cache), and eo/routing_memory.py
# (routing-outcome retrieval). All three share this one function so
# there's exactly one embedding code path, per the migration guide's own
# instruction not to duplicate it.
#
# Part 26 §4 — this used to be defined here directly, but embed_text()
# only needs os/requests, while this module also imports groq/
# openai at load time. eo/routing_memory.py wanted embed_text() without
# that SDK weight, so the function now lives in utils/embedding.py (zero
# heavy imports); the re-export itself now lives at the top of this
# file, alongside the other imports.