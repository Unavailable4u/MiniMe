"""
utils/llm_client.py — replaces utils/gemini_client.py entirely.

This module provides one generic generate_text() function (and its streaming
twin, stream_completion()) that any agent can call with its own ordered
fallback chain. Since PV-14 of the provider consolidation there are three
providers: Groq, Gemini and Anthropic. Mistral, HuggingFace, OpenRouter and
Cloudflare Workers AI are retired; a chain step that still names one of them
is skipped with a warning, and a provider this module has never heard of
raises ValueError.

A chain step is a dict:

    {"provider": "groq", "model": "openai/gpt-oss-120b", "key_env": "PROD_GROQ_120B_KEY_1"}

`key_env` is only a HINT (the key the caller would like). The key balancer
(utils/key_balancer.py, PV-07) picks the key at call time from the step's
pool (see _pool_for_step()), keeps each key under its provider limits, and
makes the call wait, hop to another key or move to the next step instead of
sleeping through a rate limit. A step may also carry "pool", "effort_class",
"max_tokens", "timeout" and "json_mode".

Anthropic (PV-02, provider "anthropic") is the one native-SDK provider: the
`anthropic` package, not the OpenAI shape. A step is the usual
{"provider": "anthropic", "model": "claude-haiku-5-5", ...} plus an optional
"effort" ("low" / "medium" / "high", default "medium"). Its own functions
(_call_anthropic_step / _stream_anthropic_step) never send temperature,
top_p, top_k, an assistant prefill or a `thinking` parameter, which Haiku 5.5
rejects or does not need; only "text" content blocks are read; max_tokens
carries extra room for hidden thinking (see _anthropic_max_tokens_for). The
client is built with max_retries=0 so this module stays the only place that
retries.

Retry policy (guide 4.2; the code is _run_chain_step() and
_handle_transient_error()). Every wait is bounded and goes through
_interruptible_sleep(), so a shutdown, a stop or a pause ends it at once.

  * Each attempt takes a lease on one key of the pool and releases it exactly
    once, before any wait or retry.
  * 429: another free key of the pool is used at once, with no wait. With no
    other key, a Retry-After of at most LLM_RETRY_AFTER_MAX_S (8 s) is waited
    out and the call retried on the same key; a longer one (or a zero quota)
    moves to the next step.
  * 5xx, timeout, connection error: retry after about 1 s, then about 2 s
    (plus up to 25% jitter), then the next step. At most 3 attempts per step.
  * 401/403 or a billing failure: the key is out of rotation for 5 minutes (the
    release does that), then the next key or the next step.
  * No key of the pool is free within the acquire wait (4 s, 20 s on the last
    step) -> the next step, recorded as a "reroute" ledger event. A pool with no
    configured key -> the step is skipped.
  * Unchanged: continuation on a "length" cut-off, prompt shrink on a 413,
    structured-list shrink, the empty-reasoning retry, shutdown/pause/cancel.
  * Every step failed -> ChainExhaustedError.

generate_text() walks the chain in order, moving to the next step only on a
rate-limit / server / transient error. A prompt or parsing error does NOT
fall through to the next provider — that would just mean the next provider
fails the same way, and it masks real bugs.

Tool calling (Notebooks Chat-First refinement, Phase 2 step 2.1 findings):
Groq (openai/gpt-oss-120b) and Gemini's OpenAI-compatible endpoint both
support OpenAI-style tool calling ("tools"/"tool_choice" in the request,
"tool_calls" in the response). One gap remains, not addressed by this module:
_call_step() doesn't pass "tools" into client.chat.completions.create(...)
and only ever reads choice.message.content -- it has no path back for
choice.message.tool_calls. classify_tool_intent() below talks to Groq
directly for that reason.
"""

import asyncio
import dataclasses
import json
import logging
import os
import random
import re
import sys
import threading
import time
from datetime import date

from anthropic import Anthropic
from anthropic import APIConnectionError as AnthropicAPIConnectionError
from anthropic import APIStatusError as AnthropicAPIStatusError
from anthropic import RateLimitError as AnthropicRateLimitError
from groq import APIConnectionError as GroqAPIConnectionError
from groq import APIStatusError as GroqAPIStatusError
from groq import Groq
from groq import RateLimitError as GroqRateLimitError
from openai import APIConnectionError as OpenAIAPIConnectionError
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

# PV-14: the key balancer (utils/key_balancer.py) is the only rate-limit
# manager of the call path. It imports nothing but eo.model_catalog and the
# standard library, so this import cannot form a cycle.
from utils import key_balancer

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
# taxonomy Phase 1 built: the five-bucket recovery table classify_error()'s
# own docstring documents (see llm_errors.py's module docstring). PV-14 adds
# is_billing_error(), checked before classify_error() because a depleted
# Anthropic balance comes back as an HTTP 400 that would otherwise be read as
# a malformed request.
from utils.llm_errors import ErrorBucket, classify_error, is_billing_error, is_zero_quota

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
        # entry here, quota reporting has nothing to show for it.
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
        # absent from QUOTA_CONFIG. Same figures as the account's Free Plan
        # Limits page, 2026-07-30 confirmation that covered the other groq
        # entries above.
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
        # today: 0/10k". The unit is neurons, not requests/tokens. PV-14: the
        # Cloudflare call path is gone; these rows are kept as DATA only
        # (eo/quota_sentinel.py still reads them until PV-15), with the
        # per-token neuron rates confirmed against Cloudflare's published
        # Workers AI pricing table on 2026-08-26.
        "@cf/meta/llama-3.3-70b-instruct-fp8-fast": {
            "neurons_rpd": 10000,
            "neurons_per_m_input_tokens": 26668,
            "neurons_per_m_output_tokens": 204805,
        },
        # The 10k/day neuron ceiling is account-wide, not per model; the
        # per-token rates below are this model's own (un-quantized 8b, so
        # do not infer them from the fp8 70b row above).
        "@cf/meta/llama-3.1-8b-instruct": {
            "neurons_rpd": 10000,
            "neurons_per_m_input_tokens": 25608,
            "neurons_per_m_output_tokens": 75147,
        },
    },
    # "github" -- retiring/retired, see the reality guide §4. Left out of
    # this rewrite deliberately rather than given a fresh per-model
    # number now.
    # "huggingface" (chat, via the router) was never a request-count product:
    # it is a monthly CREDIT pool, so a rpm/rpd/tpm figure would be a unit
    # fabrication. The string sentinel (instead of a dict of models) means
    # "deliberately unmetered", which eo/quota_sentinel.py special-cases.
    # Retired by PV-14; the row stays as data until PV-15.
    "huggingface": "unmetered_credit_pool",
    "openrouter": {
        # OR-1b. No "tpm"/"tpd" here, deliberately: OpenRouter's free tier is
        # a REQUEST count ceiling and it sends no x-ratelimit-* headers, so a
        # token figure would be fabricated. rpm=20, rpd=50 are OpenRouter's
        # published per-key free-tier limits as of 2026-08-23 (the daily
        # figure rises to 1000 after a one-time credit purchase). Retired by
        # PV-14; the row stays as data until PV-15.
        "openrouter/free": {"rpm": 20, "rpd": 50},
    },
}

# Quota-reality fix, §4 (2026-07-30): GitHub Models retired in full.
# PV-14 retires Mistral, HuggingFace (router), OpenRouter and Cloudflare
# Workers AI the same way: their base URLs, client getters and call paths are
# gone from this module, and QUOTA_CONFIG above keeps their old rows only
# because eo/quota_sentinel.py and the rate-ledger module still read it
# (PV-15 removes both). The three providers left are Groq, Gemini and
# Anthropic.

# Gemini's OpenAI-compatibility layer: a normal OpenAI client pointed at
# GEMINI_BASE_URL, so no new SDK dependency and no new branch in _call_step()
# (it is already provider-agnostic OpenAI-shaped). Confirmed current against
# Google's own OpenAI-compatibility docs at wiring time; Google has iterated
# on this path before, so re-verify against
# https://ai.google.dev/gemini-api/docs/openai if calls start 404ing.
# Trailing slash matters -- Google's own examples include it.
GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"

# Bug fix (2026-09-13, SGA Groq-latency audit): _call_step()'s reasoning
# suppression used to apply to OpenRouter only. Every Groq-hosted
# model this codebase calls directly -- openai/gpt-oss-120b/20b and
# qwen/qwen3.6-27b -- is ALSO a reasoning model that thinks by default
# on Groq (confirmed against console.groq.com/docs/reasoning), so every
# direct-Groq call was silently paying for hidden chain-of-thought tokens even
# on a trivial "Hi." Those reasoning tokens count fully against the model's
# tpm budget.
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
# 2026-08-16 free/developer-tier deprecation, gemini) don't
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
    # PV-14: a connection failure or a timeout (APITimeoutError is a subclass
    # of APIConnectionError in all three SDKs) carries no status code. The
    # guide's policy retries it like a 5xx (1 s, then 2 s, then the next step),
    # so it must reach _handle_transient_error() instead of escaping as a hard
    # error.
    GroqAPIConnectionError, OpenAIAPIConnectionError, AnthropicAPIConnectionError,
)

# The name every caller and test knows. Before PV-14 it also held the
# Cloudflare REST error type; that call path is gone, so the two tuples are
# the same now. Both names stay.
_TRANSIENT_ERRORS = _TRANSIENT_SDK_ERRORS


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

    Not underscore-prefixed, unlike _EmptyReasoningBudgetError above -- eo/executor.py's _run_loop()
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
    Returns None if neither is present -- e.g. a connection failure or a
    timeout, which carries no HTTP status at all."""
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


def _explicit_retry_after_seconds(exc) -> "float | None":
    """PV-14: the Retry-After the provider ACTUALLY stated for this error, or
    None when it stated none. Unlike _retry_after_seconds() above this never
    invents a default, because the retry policy treats "no figure" and "a short
    figure" differently from a long one. Reads, in order, a real `Retry-After`
    response header (a number of seconds; an HTTP-date is ignored) and Groq's
    "try again in 8m5.568s" wording inside the message. Never raises."""
    try:
        response = getattr(exc, "response", None)
        headers = getattr(response, "headers", None) if response is not None else None
        if headers:
            value = headers.get("retry-after") or headers.get("Retry-After")
            if value:
                try:
                    seconds = float(value)
                except (TypeError, ValueError):
                    seconds = None
                if seconds is not None and seconds >= 0:
                    return seconds
        return _seconds_from_retry_after_text(str(exc))
    except Exception:
        return None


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

    _max_tokens_for()'s flat defaults can alone exceed a model's real
    per-minute budget. Before this fix, a 413 caused that way was
    unrecoverable via retry-in-place:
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
    """PV-14: takes a key out of rotation after an AUTH or BILLING failure (a
    401/403, or a depleted balance), through the key balancer, for the
    balancer's UNHEALTHY_S (5 minutes). Nothing is written to Redis any more.

    A 429 is deliberately NOT a reason to mark a key unhealthy: the balancer
    already blocks the key for the provider's own Retry-After when the lease is
    released with outcome "rate_limited", and a rate limit says nothing about
    the key itself. Any other error does nothing either.

    Never raises -- same contract as log_usage(): bookkeeping must not take
    down the call that triggered it."""
    try:
        if is_billing_error(exc) or _status_code_from_exc(exc) in _PERMANENT_ERROR_STATUS_CODES:
            key_balancer.mark_unhealthy(key_id)
    except Exception as mark_exc:
        print(f"  [llm_client] marking {key_id} unhealthy failed (non-fatal): {mark_exc}")


def _set_ledger_cooldown(provider: str, key_id: str, wait_seconds: float) -> None:
    """PV-14: no-op, kept so existing callers keep importing. A rate-limit wait
    is the key balancer's job now (it blocks the key when a lease is released
    as "rate_limited"); nothing is written to Redis."""
    return None


def _model_cooldown_id(key_id: str, model: str) -> str:
    """Audit fix 2026-09-25: a (key, MODEL) identifier. Unchanged by PV-14 and
    kept for its callers; nothing in this module cools a key down per model any
    more (the balancer works per key)."""
    return f"{key_id}::{model}"


def _is_cooling_down(provider: str, key_id: str, model: str = None) -> bool:
    """PV-14: True while the key balancer holds `key_id` out of rotation (a 429
    block or an auth/billing failure). Fails toward "available" on any error:
    a key that is really broken just fails again and is blocked again."""
    try:
        return bool(key_balancer.is_blocked(key_id))
    except Exception:
        return False


_client_cache = {}


def _get_groq(key_env: str, timeout: float = None) -> Groq:
    """Groq client for the key variable `key_env`, or None when it is unset or
    blank. PV-14: the key is read through the model catalog (`api_key()`), the
    one reader of key variables, like _get_anthropic()."""
    key = _model_catalog.api_key(key_env)
    if not key:
        return None
    cache_key = ("groq", key_env, timeout)
    if cache_key not in _client_cache:
        kwargs = {"api_key": key}
        if timeout is not None:
            kwargs["timeout"] = timeout
        _client_cache[cache_key] = Groq(**kwargs)
    return _client_cache[cache_key]


def _get_gemini(key_env: str, timeout: float = None) -> OpenAI:
    """Gemini's OpenAI-compatibility layer takes a normal OpenAI client pointed
    at GEMINI_BASE_URL, so no new SDK dependency and no new branch in
    _call_step() (it's already provider-agnostic OpenAI-shaped). The key is
    read through the model catalog (`api_key()`); None when it is unset or
    blank."""
    key = _model_catalog.api_key(key_env)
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
    """Native Anthropic client (PD-2). Like _get_groq() and _get_gemini() it
    reads the key through the model catalog (`api_key()`), the one reader of
    key variables from PV-01 on.

    max_retries=0 is REQUIRED: this module already retries (and rotates keys
    and steps); the SDK's own retries on top would multiply attempts and
    cost, and would hide 429s from the retry logic that needs to see them.
    Returns None when the key is unset, like the other getters, so the chain
    walker skips the step."""
    key = _model_catalog.api_key(key_env)
    if not key:
        return None
    effective_timeout = timeout if timeout is not None else _ANTHROPIC_DEFAULT_TIMEOUT_S
    cache_key = ("anthropic", key_env, effective_timeout)
    if cache_key not in _client_cache:
        _client_cache[cache_key] = Anthropic(
            api_key=key, timeout=effective_timeout, max_retries=0)
    return _client_cache[cache_key]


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
    """OpenAI-SDK-shaped call, used for groq and gemini. Returns
    (text, usage, finish_reason, headers) — usage is the provider SDK's usage
    object (has .total_tokens on both, since they're OpenAI-compatible
    chat.completions responses) or None if the response didn't include one;
    `headers` is the raw HTTP response headers (best-effort, a missing mapping
    is a normal outcome and not an error).

    Empty-output guard: a reasoning model can spend the entire max_tokens
    budget on hidden reasoning and return finish_reason == "length" with an
    EMPTY message.content. That is silent -- no exception, no error field,
    just an empty string that looks like a normal (if unhelpful) response to
    any caller that doesn't check for it. For groq and gemini this raises
    _EmptyReasoningBudgetError so the dispatch closure in _walk_chain_once()
    can retry the step once with a larger budget instead of propagating an
    empty string downstream. Callers that call _call_step() directly (bypassing
    generate_text()) see this exception rather than a swallowed empty string --
    that's intentional; there's no safe default text to return here.

    finish_reason is the third element of the tuple: "length" when the
    provider stopped because it hit max_tokens (real, partial output exists
    and is worth keeping) versus "stop" for a normal completion.

    max_tokens is an explicit argument (generate_text() always resolves a real
    value via _max_tokens_for()); left None/falsy, the key is not sent at all.
    """
    # Bug fix (2026-08-28, injection-guard audit): the system message was
    # always included, even when system_prompt is "" -- it was
    # unconditionally appended as {"role": "system", "content": ""}. That's
    # fine for ordinary chat models, but single-label classification models
    # served behind this same /chat/completions shape (e.g. Groq's
    # llama-prompt-guard-2-86m, see eo/injection_guard.py) reject any request
    # that isn't exactly one user message with a 400 ("messages must contains
    # a single user message for text classification models"). Omitting the
    # system message entirely when it's empty/falsy fixes the 400 for
    # classifier-shaped callers while being a no-op for every existing
    # chat-model caller, which always passes a real system_prompt.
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
    if provider == "groq":
        # Bug fix (2026-09-13, SGA Groq-latency audit): reasoning suppression
        # for direct Groq calls -- see _GROQ_REASONING_EFFORT_BY_MODEL's
        # module-level comment for why this is a per-model value rather than a
        # single flag, and why models absent from that map are deliberately
        # left alone rather than guessing a value that would 400.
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
    if provider in _EMPTY_REASONING_GUARD_PROVIDERS and not text and finish_reason == "length":
        raise _EmptyReasoningBudgetError(
            model=model, usage=usage, finish_reason=finish_reason,
        )
    return text, usage, finish_reason, headers


# Providers whose OpenAI-shaped reply can come back empty with
# finish_reason == "length" because hidden reasoning used the whole budget.
_EMPTY_REASONING_GUARD_PROVIDERS = ("groq", "gemini")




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
# generate_text()/_call_step() above still don't accept a `tools` kwarg at
# all -- that's the two gaps flagged in this module's own docstring (step
# 2.1 findings), and wiring `tools` through the *entire* multi-provider
# chain is real, separate work, not required by step 2.5's actual scope:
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
CLASSIFY_INTENT_KEY_ENV = "GROQ_API_KEY"  # PV-14: compatibility only; classify_tool_intent() uses the groq-120b pool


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

    # PV-14: the key comes from the groq-120b pool (the pool of
    # CLASSIFY_INTENT_MODEL) -- its first configured key; CLASSIFY_INTENT_KEY_ENV
    # stays only for compatibility and as the fallback when the pool is empty.
    try:
        _pool_key_names = _model_catalog.pool_keys("groq-120b")
    except Exception:
        _pool_key_names = []
    _classify_key = _pool_key_names[0] if _pool_key_names else CLASSIFY_INTENT_KEY_ENV
    client = _get_groq(_classify_key)
    if client is None:
        return {"tool_calls": [], "ambiguous": False, "content": None,
                 "error": f"{_classify_key} not set"}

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
    """Phase 8c -- best-effort per-task counter of how the retry policy
    actually behaved during this run, read back at the end of
    api/task_runner.py's run_task() via
    eo/quota_sentinel.get_ledger_event_counts(). `kind` is one of:
      "wait"             -- the step waited for a key (a Retry-After within
                             the balancer's limit) and retried in place.
      "reroute"          -- a step was given up on in favor of the next
                             one: its pool was busy, its Retry-After was
                             too long to wait, or its quota is zero.
      "provider_failure" -- a call actually went out and came back
                             with a transient provider error (rate
                             limit/5xx/timeout) -- a genuine failure,
                             and the thing the per-task summary needs to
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

    Phase 3c: the actual extraction lives in the shared
    _extract_total_tokens() helper (_balancer_actual_tokens() needs the
    identical tolerant unwrap), so it's factored out rather than copied."""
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
    dispatch to response) -- it deliberately does NOT include the wait
    for a key lease (key_balancer.acquire()) or any sleep-and-retry time
    from a prior failed attempt on this same step. This is "how long did the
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
# _call_step() previously left max_tokens unset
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
    step["max_tokens"] (set by the caller's chain definition) always wins.

    Otherwise a model-family default (REASONING_MODEL_MAX_TOKENS for a model
    matching _REASONING_MODEL_HINTS, DEFAULT_MAX_TOKENS otherwise) plus the
    room the step's effort level needs for hidden reasoning, never above the
    catalog's max_output_tokens for the model.

    PV-14: this no longer caps the budget at a per-model tokens-per-minute
    figure. The key balancer's pool budgets are the limit now: the engine
    fits the result under them for every call (_fit_max_tokens_to_pool()),
    and shrinks it again on a "too large" refusal.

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
    return _within_catalog(default + headroom)


def _estimate_tokens_for_call(system_prompt: str, user_content: str) -> int:
    """Phase 3 (§PHASE 2 'Pre-flight estimation') -- rough chars/4
    heuristic. Doesn't need to be exact: it only sizes the key lease the
    balancer grants before a call goes out, and the lease is corrected to the
    real usage (_balancer_actual_tokens()) when the call returns."""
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
    upcoming and in-progress wait in this module (_interruptible_sleep(),
    which every rate-limit and balancer wait goes through) will raise ShutdownRequested at its next checkpoint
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
    """The only way this module waits. Waits in short slices so a shutdown
    request lands within ~0.5 s instead of after the full duration (a shutdown
    ends the wait at once: the wait is on the shutdown event itself, not a
    plain sleep).

    NEW — Patch 7: also pause-aware, not just shutdown-aware, since
    both are "stop what you're doing at the next safe checkpoint"
    signals. When session_id is given, each slice also checks
    pause_requested:{session_id} on the bus and raises
    PauseRequestedMidRetry if it's been set. session_id defaults to
    None so callers with no session context (if any) keep the old
    shutdown-only behavior.

    PV-14: the key balancer's waits go through here too (see _balancer_wait())."""
    from memory.bus import read as bus_read   # deferred -- avoid import cycle
    remaining = seconds
    while remaining > 0:
        if _SHUTDOWN_REQUESTED.is_set():
            raise ShutdownRequested("shutdown requested during rate-limit wait")
        if session_id and bus_read(f"pause_requested:{session_id}", default=False):
            raise PauseRequestedMidRetry("pause requested during rate-limit wait")
        slice_s = min(0.5, remaining)
        if _SHUTDOWN_REQUESTED.wait(slice_s):
            raise ShutdownRequested("shutdown requested during rate-limit wait")
        remaining -= slice_s



# --------------------------------------------------------------------------
# PV-14 -- helpers of the retry engine on the key balancer (guide 4.2).
# --------------------------------------------------------------------------

_engine_logger = logging.getLogger("utils.llm_client.engine")


def _balancer_wait(seconds: float, session_id: str = None) -> None:
    """The one function every key-balancer wait goes through: a stopped or
    over-limit run raises RunStopped first (eo/run_guard.py), then the wait
    itself is _interruptible_sleep(), which raises ShutdownRequested on a
    shutdown and PauseRequestedMidRetry on a pause. The balancer cannot import
    this module (this module imports it), so the waiter is injected below."""
    if session_id:
        from eo import run_guard
        run_guard.raise_if_stopped(session_id)
    _interruptible_sleep(seconds, session_id)


key_balancer.set_waiter(_balancer_wait)


# Providers that were part of the free-tier chains and are gone. A step that
# still names one is skipped with one warning per provider; a provider this
# module has never known raises ValueError.
_RETIRED_PROVIDERS = ("mistral", "huggingface", "openrouter", "cloudflare")
_retired_provider_warned: set = set()

# The pool a step of this provider falls back to when nothing names its pool.
_PROVIDER_DEFAULT_POOL = {"groq": "groq-120b", "gemini": "gemini", "anthropic": "anthropic"}


def _skip_retired_provider(provider: str, model: str, agent_name: str) -> bool:
    """True (after saying so) when `provider` is a retired one."""
    if provider not in _RETIRED_PROVIDERS:
        return False
    if provider not in _retired_provider_warned:
        _retired_provider_warned.add(provider)
        _engine_logger.warning(
            "chain step for retired provider %r skipped (PV-14 keeps groq, gemini and anthropic)", provider)
    print(f"  [{agent_name}] {provider}:{model} skipped — {provider} is retired.")
    return True


def _pool_for_step(step: dict) -> "str | None":
    """The key pool a step draws its key from, in this order:

      1. step["pool"], when it names a pool of the catalog;
      2. the pool of the step's catalog model (model_key_for());
      3. the pool whose key prefix (or dev key) the step's key_env carries,
         within the step's provider;
      4. the provider's first pool (groq-120b, gemini, anthropic).

    None for a provider with no pool (the caller raises or skips)."""
    pools = _model_catalog.POOLS
    pool = step.get("pool")
    if isinstance(pool, str) and pool in pools:
        return pool
    provider = step.get("provider")
    model_key = _model_catalog.model_key_for(provider, step.get("model"))
    if model_key:
        return _model_catalog.MODELS[model_key]["pool"]
    key_env = step.get("key_env")
    if isinstance(key_env, str) and key_env:
        for name, spec in pools.items():
            if spec["provider"] == provider and (
                    key_env.startswith(spec["key_prefix"]) or key_env == spec["dev_key_env"]):
                return name
    return _PROVIDER_DEFAULT_POOL.get(provider)


def _client_for(provider: str, key_env: str, timeout: float = None):
    """The SDK client of `provider` for the key variable `key_env` (None when
    the variable is unset). The getter is looked up when called, so a test can
    replace _get_groq / _get_gemini / _get_anthropic."""
    getter = {"groq": _get_groq, "gemini": _get_gemini, "anthropic": _get_anthropic}.get(provider)
    if getter is None:
        raise ValueError(f"Unknown provider '{provider}' in chain.")
    return getter(key_env, timeout)


def _fit_max_tokens_to_pool(pool: str, est_input_tokens: int, max_tokens: "int | None") -> "int | None":
    """Shrinks max_tokens so the call can ever be granted a lease. The balancer
    refuses at once ("too_large") a call whose estimated input plus max_tokens
    exceeds one key's tokens-per-minute budget, and whose max_tokens alone
    exceeds its output budget; with the small budgets of a dev key (Groq free
    tier: 8,000 tpm x 0.7) the default of 8,192 would be refused on every call.
    Only a shrink that leaves at least _MIN_SHRUNK_MAX_TOKENS is applied: when
    the prompt alone nearly fills the budget the call is left as it is, and the
    balancer's refusal moves the chain on to the next step."""
    if not max_tokens:
        return max_tokens
    try:
        budgets = key_balancer.pool_budgets(pool)
    except Exception:
        return max_tokens
    room = max_tokens
    if budgets.get("tpm"):
        room = min(room, budgets["tpm"] - est_input_tokens)
    if budgets.get("otpm"):
        room = min(room, budgets["otpm"])
    if room >= max_tokens or room < _MIN_SHRUNK_MAX_TOKENS:
        return max_tokens
    return room


def _balancer_actual_tokens(usage) -> "tuple | None":
    """(uncached input tokens, output tokens) of a finished call, the figure the
    balancer replaces its estimate with; None when the provider gave no usable
    usage (the lease then keeps its estimate)."""
    if usage is None:
        return None

    def _num(name):
        value = getattr(usage, name, None)
        if value is None and isinstance(usage, dict):
            value = usage.get(name)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return int(value)

    prompt, completion = _num("prompt_tokens"), _num("completion_tokens")
    if prompt is None and completion is None:
        total = _extract_total_tokens(usage)
        if isinstance(total, bool) or not isinstance(total, (int, float)):
            return None
        return int(total), 0
    cached = getattr(getattr(usage, "prompt_tokens_details", None), "cached_tokens", 0)
    cached = int(cached) if isinstance(cached, (int, float)) and not isinstance(cached, bool) else 0
    return max(0, (prompt or 0) - cached), completion or 0


def _is_oversize_request(exc) -> bool:
    """True for the "Limit X, Requested Y" 413 with Y > X: the single request
    is bigger than the whole per-minute budget, so waiting can never help."""
    match = _REQUEST_TOO_LARGE_LIMIT_PATTERN.search(str(exc))
    return bool(match and int(match.group("requested")) > int(match.group("limit")))


def _lease_outcome_for(exc) -> "tuple[str, tuple | None, float | None]":
    """How a failed call is reported to the balancer when its lease is
    released: (outcome, actual_tokens, retry_after_s).

      shutdown / stop / pause               -> cancelled, (0, 0)
      billing (checked before the status)   -> billing, (0, 0)
      401 / 403                             -> auth, (0, 0)
      429, or the rate-window bucket except
        the oversize 413                    -> rate_limited, (0, 0), the
                                               provider's own Retry-After
      400, context length, oversize 413     -> ok, (0, 0): our request was
                                               refused, the key is fine
      5xx                                   -> server_error, (0, 0)
      no status (connection, timeout)       -> timeout, (0, 0)
      any other exception                   -> server_error, (0, 0)
    """
    if isinstance(exc, (ShutdownRequested, PauseRequestedMidRetry)):
        return "cancelled", (0, 0), None
    if is_billing_error(exc):
        return "billing", (0, 0), None
    status = _status_code_from_exc(exc)
    if status in _PERMANENT_ERROR_STATUS_CODES:
        return "auth", (0, 0), None
    if isinstance(exc, _EmptyReasoningBudgetError):
        return "ok", _balancer_actual_tokens(exc.usage), None
    bucket = classify_error(exc)
    if status == 429 or bucket == ErrorBucket.RATE_LIMIT_WINDOW:
        if status != 429 and _is_oversize_request(exc):
            return "ok", (0, 0), None
        return "rate_limited", (0, 0), _explicit_retry_after_seconds(exc)
    if bucket in (ErrorBucket.CONTEXT_LENGTH_EXCEEDED, ErrorBucket.MALFORMED_REQUEST):
        return "ok", (0, 0), None
    if status is None:
        return ("timeout" if isinstance(exc, _TRANSIENT_SDK_ERRORS) else "server_error"), (0, 0), None
    return "server_error", (0, 0), None


def _release_lease(lease, outcome: str, actual_tokens, retry_after_s=None) -> None:
    """Releases a lease; never raises (the balancer ignores a second release)."""
    try:
        key_balancer.release(lease, actual_tokens=actual_tokens, outcome=outcome,
                             retry_after_s=retry_after_s)
    except Exception as release_exc:
        _engine_logger.warning("lease release failed (non-fatal): %s", release_exc)


def _pool_has_other_free_key(pool: str, failed_key: str) -> bool:
    """True when the pool holds another configured key that the balancer is not
    holding out of rotation right now."""
    try:
        return any(name != failed_key and not key_balancer.is_blocked(name)
                   for name in _model_catalog.pool_keys(pool))
    except Exception:
        return False


@dataclasses.dataclass
class _StepState:
    """Counters of ONE chain step's retries in place, reset for every step.
    `next_wait_s` is the acquire wait the next attempt needs (a Retry-After to
    sit out); None means the normal wait."""
    shrinks: int = 0
    rate_limit_retries: int = 0
    transient_retries: int = 0
    key_hops: int = 0
    next_wait_s: "float | None" = None


# Per-step limits of the retry policy (guide 4.2). Waits themselves are the
# balancer's settings: LLM_ACQUIRE_WAIT_S, LLM_ACQUIRE_WAIT_LAST_S,
# LLM_RETRY_AFTER_MAX_S.
_RATE_LIMIT_RETRIES_PER_STEP = 2      # waits for a short Retry-After, per step
_KEY_HOPS_PER_STEP = 2                # retries on another key, per step
_TRANSIENT_ATTEMPTS_PER_STEP = 3      # 5xx / timeout / connection: attempts, per step
_TRANSIENT_BACKOFF_SECONDS = (1.0, 2.0)
_TRANSIENT_JITTER_FRACTION = 0.25
_RETRY_AFTER_PAD_SECONDS = 0.5        # sit out a Retry-After a little longer than stated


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


def _handle_transient_error(exc, provider: str, key, model: str, pool: "str | None", chain: list,
                             index: int, is_last: bool, label: str, agent_name: str,
                             system_prompt: str, prompt_for_step: str, user_content: str,
                             accumulated_text: str, state: "_StepState", session_id: str = None,
                             max_tokens: "int | None" = None) -> "tuple[str, str, str, int | None]":
    """PV-14 -- decides what to do about a failed call (guide 4.2). The key
    balancer already learnt the outcome when the lease was released, so this
    function neither marks nor cools anything down; it only picks the next move
    and keeps the per-step counters in `state`.

    `key` is the key variable NAME the failed call used. `pool` is the step's
    key pool (None when it has none).

    Returns (action, user_content, accumulated_text, max_tokens):
      "raise"          -- the caller re-raises the exception being handled
                          (a malformed request: our own payload is wrong).
      "retry-in-place" -- the caller attempts THIS step again now. Any wait
                          has already happened (a backoff slept here) or is
                          left to the next acquire (state.next_wait_s).
      "next-step"      -- the caller moves on to the next chain step.

    In order:
      1. A billing error is treated like a permanent auth error. It is
         checked first because a depleted Anthropic balance comes back as an
         HTTP 400 that classify_error() reads as malformed.
      2. Auth / billing: the key is out of rotation already; hop to another
         key of the pool (at most _KEY_HOPS_PER_STEP times), else next step.
      3. Too large (context length, or the "Requested > Limit" 413): shrink
         the prompt and max_tokens and retry in place, at most
         _MAX_REQUEST_TOO_LARGE_RETRIES times.
      4. Rate limit: zero quota -> next step; another free key -> retry on it
         at once; else a Retry-After within the balancer's retry_after_max_s
         is waited out (by the next acquire), at most
         _RATE_LIMIT_RETRIES_PER_STEP times; a longer one -> next step.
      5. Malformed -> raise.
      6. Network / 5xx / timeout: back off 1 s, then 2 s (plus jitter) through
         _interruptible_sleep(), _TRANSIENT_ATTEMPTS_PER_STEP attempts in all.
    """
    settings = key_balancer.get_balancer().settings
    bucket = ErrorBucket.PERMANENT_AUTH if is_billing_error(exc) else classify_error(exc)

    if bucket == ErrorBucket.PERMANENT_AUTH:
        keys = _model_catalog.pool_keys(pool) if pool else []
        if len(keys) > 1 and state.key_hops < min(_KEY_HOPS_PER_STEP, len(keys) - 1):
            state.key_hops += 1
            print(f"  [{agent_name}] {label} (key {key}) failed with an auth or billing "
                  f"error ({exc.__class__.__name__}) -- key out of rotation, retrying on "
                  f"another key of the pool (hop {state.key_hops}).")
            return "retry-in-place", user_content, accumulated_text, max_tokens
        if not is_last:
            print(f"  [{agent_name}] {label} (key {key}) failed with an auth or billing "
                  f"error ({exc.__class__.__name__}) -- falling back to next in chain...")
        return "next-step", user_content, accumulated_text, max_tokens

    oversize = bucket == ErrorBucket.RATE_LIMIT_WINDOW and _is_oversize_request(exc)
    if bucket == ErrorBucket.CONTEXT_LENGTH_EXCEEDED or oversize:
        # A genuine per-request size ceiling: shrinking is the one recovery
        # that helps (waiting never does, and another key has the same limit).
        if state.shrinks < _MAX_REQUEST_TOO_LARGE_RETRIES:
            shrunk = _shrink_prompt_for_retry(user_content, exc)
            shrunk_max_tokens = _shrink_max_tokens_for_retry(max_tokens, exc)
            state.shrinks += 1
            print(f"  [{agent_name}] {label} rejected the request as too large "
                  f"({exc.__class__.__name__}) -- shrinking prompt from "
                  f"{len(user_content)} to {len(shrunk)} chars (max_tokens {max_tokens} -> "
                  f"{shrunk_max_tokens}) and retrying {label} in place "
                  f"(attempt {state.shrinks}/{_MAX_REQUEST_TOO_LARGE_RETRIES})...")
            # stale partial output no longer matches the shrunk prompt
            return "retry-in-place", shrunk, "", shrunk_max_tokens
        if not is_last:
            print(f"  [{agent_name}] {label} still too large after "
                  f"{_MAX_REQUEST_TOO_LARGE_RETRIES} in-place shrinks, "
                  f"falling back to next in chain...")
        return "next-step", user_content, accumulated_text, max_tokens

    if bucket == ErrorBucket.RATE_LIMIT_WINDOW:
        if is_zero_quota(exc):
            # Our quota on this model is ZERO (e.g. a free tier not granted):
            # neither a wait nor another key of the same account helps.
            print(f"  [{agent_name}] {label} (key {key}) has zero quota granted -- "
                  f"moving to the next chain step.")
            _record_ledger_event(session_id, "reroute")
            return "next-step", user_content, accumulated_text, max_tokens
        if pool and _pool_has_other_free_key(pool, key) and state.key_hops < _KEY_HOPS_PER_STEP:
            state.key_hops += 1
            print(f"  [{agent_name}] {label} (key {key}) hit {exc.__class__.__name__} "
                  f"(rate limit) -- retrying at once on another key of the pool "
                  f"(hop {state.key_hops}).")
            return "retry-in-place", user_content, accumulated_text, max_tokens
        explicit = _explicit_retry_after_seconds(exc)
        wait = explicit if explicit is not None else key_balancer.DEFAULT_RETRY_AFTER_S
        if wait <= settings.retry_after_max_s and state.rate_limit_retries < _RATE_LIMIT_RETRIES_PER_STEP:
            state.rate_limit_retries += 1
            state.next_wait_s = wait + _RETRY_AFTER_PAD_SECONDS
            print(f"  [{agent_name}] {label} (key {key}) hit {exc.__class__.__name__} "
                  f"(rate limit, Retry-After ~{wait:.1f}s) -- waiting for a free key and "
                  f"retrying in place (attempt {state.rate_limit_retries}/"
                  f"{_RATE_LIMIT_RETRIES_PER_STEP}).")
            _record_ledger_event(session_id, "wait")
            return "retry-in-place", user_content, accumulated_text, max_tokens
        print(f"  [{agent_name}] {label} (key {key}) hit {exc.__class__.__name__} "
              f"(rate limit, Retry-After ~{wait:.0f}s) -- too long to wait, "
              f"moving to the next chain step.")
        _record_ledger_event(session_id, "reroute")
        return "next-step", user_content, accumulated_text, max_tokens

    if bucket == ErrorBucket.MALFORMED_REQUEST:
        # Our own payload is wrong. Never retry unchanged -- retrying would
        # fail identically. Surface it to the caller as the real bug it is.
        print(f"  [{agent_name}] {label} rejected the request as malformed "
              f"({exc.__class__.__name__}) -- this is a bug in the request itself, "
              f"not a transient failure. Not retrying; raising.")
        return "raise", user_content, accumulated_text, max_tokens

    # ErrorBucket.TRANSIENT_NETWORK -- 5xx, timeout, connection failure.
    if state.transient_retries < _TRANSIENT_ATTEMPTS_PER_STEP - 1:
        delay = (_TRANSIENT_BACKOFF_SECONDS[state.transient_retries]
                 * (1 + random.uniform(0, _TRANSIENT_JITTER_FRACTION)))
        state.transient_retries += 1
        print(f"  [{agent_name}] {label} failed ({exc.__class__.__name__}, "
              f"TRANSIENT_NETWORK) -- retrying in place after {delay:.1f}s "
              f"(attempt {state.transient_retries + 1}/{_TRANSIENT_ATTEMPTS_PER_STEP}).")
        _interruptible_sleep(delay, session_id)
        return "retry-in-place", user_content, accumulated_text, max_tokens
    if not is_last:
        print(f"  [{agent_name}] {label} failed ({exc.__class__.__name__}, "
              f"TRANSIENT_NETWORK) {_TRANSIENT_ATTEMPTS_PER_STEP} times, "
              f"falling back to next in chain...")
    return "next-step", user_content, accumulated_text, max_tokens


def _run_chain_step(chain: list, index: int, is_last: bool, provider: str, model: str, key,
                     label: str, system_prompt: str, user_content: str, accumulated_text: str,
                     continuations_used: int, allow_continuation: bool, agent_name: str,
                     session_id, tier, path, domain, call_fn,
                     max_tokens: "int | None" = None, *, pool: "str | None" = None,
                     timeout: "float | None" = None) -> "tuple[str, str, str, int, object]":
    """PV-14 -- the one per-step attempt loop of generate_text().

    Each attempt: stop check -> size the call -> lease a key from the step's
    pool (key_balancer.acquire) -> call -> release the lease -> finish-reason
    handling. The lease is held for the call only: it is released (in a
    finally) BEFORE the finish-reason handling and before any sleep or retry
    in _handle_transient_error(), so a waiting caller never holds a key.

    `call_fn(client, prompt, max_tokens)` makes the one provider call with the
    SDK client of the leased key and returns (text, usage, finish_reason,
    headers). `key` is only the PREFERRED key hint for the balancer (the
    step's key_env); the key actually used is lease.key_env, and that is the
    name every usage record carries. `pool` is the step's key pool (derived
    from the step when None).

    Returns (action, full_text, accumulated_text, continuations_used, last_exc):
      "return"    -- full_text is a complete answer.
      "next-step" -- this step is spent; the caller carries the returned
                     accumulated_text / continuations_used to the next step.
    A malformed request propagates out as the original exception.
    ShutdownRequested, RunStopped and PauseRequestedMidRetry always propagate.
    """
    if pool is None:
        pool = _pool_for_step({"provider": provider, "model": model, "key_env": key})
    if pool is None:
        raise ValueError(f"[{agent_name}] no key pool for {label}")
    settings = key_balancer.get_balancer().settings
    state = _StepState()
    last_exc = None
    while True:
        prompt_for_step = (
            _continuation_prompt(user_content, accumulated_text)
            if accumulated_text else user_content
        )
        # A run that was stopped or went over its hard ceiling must not spend
        # more quota: check before every attempt.
        if session_id:
            from eo import run_guard
            run_guard.raise_if_stopped(session_id)
        est_in = _estimate_tokens_for_call(system_prompt, prompt_for_step)
        fitted = _fit_max_tokens_to_pool(pool, est_in, max_tokens)
        if fitted != max_tokens:
            print(f"  [{agent_name}] {label} max_tokens {max_tokens} -> {fitted} "
                  f"(sized for ~{est_in} input tokens under the pool's per-minute budget)")
            max_tokens = fitted
        base_wait = settings.acquire_wait_last_s if is_last else settings.acquire_wait_s
        max_wait = max(base_wait, state.next_wait_s or 0.0)
        state.next_wait_s = None
        # acquire() sits OUTSIDE the generic `except Exception` below: a
        # shutdown, stop or pause raised from a balancer wait must reach the
        # caller as itself, not be wrapped into ChainExhaustedError.
        try:
            lease = key_balancer.acquire(pool, (est_in, max_tokens or 0), preferred=key,
                                         session_id=session_id, max_wait_s=max_wait)
        except key_balancer.PoolHasNoKeys as exc:
            print(f"  [{agent_name}] {label} skipped — pool {pool} has no configured key.")
            last_exc = exc
            break
        except key_balancer.PoolBusy as exc:
            print(f"  [{agent_name}] {label} skipped — pool {pool} busy ({exc.reason}).")
            last_exc = exc
            _record_ledger_event(session_id, "reroute")
            break
        try:
            _rel_outcome, _rel_actual, _rel_retry_after = "cancelled", (0, 0), None
            _skip_step = False
            try:
                client = _client_for(provider, lease.key_env, timeout)
                if client is None:
                    print(f"  [{agent_name}] {label} skipped — {lease.key_env} not set.")
                    _rel_outcome = "ok"
                    _skip_step = True
                else:
                    _traced = _traced_generation(label, model, system_prompt, prompt_for_step,
                                                  agent_name, session_id, tier, path, domain)
                    _call_start = time.perf_counter()
                    try:
                        text, usage, finish_reason, _headers = call_fn(client, prompt_for_step, max_tokens)
                    except BaseException as _call_exc:
                        _rel_outcome, _rel_actual, _rel_retry_after = _lease_outcome_for(_call_exc)
                        _end_traced_generation(_traced, agent_name, label, None, None, None,
                                                exc_info=sys.exc_info())
                        raise
                    _call_elapsed_ms = (time.perf_counter() - _call_start) * 1000
                    _rel_outcome, _rel_actual = "ok", _balancer_actual_tokens(usage)
                    _end_traced_generation(_traced, agent_name, label, text, usage, finish_reason)
                    _log_usage(provider, lease.key_env, usage, session_id, tier, path, agent_name,
                               domain=domain, model=model)
                    _record_call_log(provider=provider, model=model, key_id=lease.key_env,
                                      agent_name=agent_name, session_id=session_id, tier=tier,
                                      path=path, domain=domain, usage=usage,
                                      elapsed_ms=_call_elapsed_ms, finish_reason=finish_reason)
                    _record_usage_ledger(provider=provider, model=model, agent_name=agent_name,
                                          session_id=session_id, usage=usage)
                    _reasoning_tokens = getattr(
                        getattr(usage, "completion_tokens_details", None), "reasoning_tokens", None)
                    if _reasoning_tokens:
                        print(f"  [TIMING] {agent_name} {label}: reasoning_tokens={_reasoning_tokens}")
            finally:
                _release_lease(lease, _rel_outcome, _rel_actual, _rel_retry_after)
            if _skip_step:
                break
            full_text = accumulated_text + text
            _action, accumulated_text, continuations_used = _handle_finish_reason(
                accumulated_text, full_text, finish_reason, allow_continuation,
                continuations_used, is_last, label, agent_name)
            if _action == "next-step":
                break  # next chain step (or end-of-chain truncated-output handling)
            return "return", full_text, accumulated_text, continuations_used, last_exc
        except _TRANSIENT_ERRORS as exc:
            last_exc = exc
            _record_ledger_event(session_id, "provider_failure")
            (_action, user_content, accumulated_text, max_tokens) = _handle_transient_error(
                exc, provider, lease.key_env, model, pool, chain, index, is_last, label,
                agent_name, system_prompt, prompt_for_step, user_content, accumulated_text,
                state, session_id=session_id, max_tokens=max_tokens)
            if _action == "raise":
                raise
            if _action == "retry-in-place":
                continue
            break
        except (ShutdownRequested, PauseRequestedMidRetry):
            # Shutdown, stop (RunStopped) and pause are signals for the
            # caller (eo/executor.py), never provider failures.
            raise
        except Exception as _hard_exc:
            # A genuinely non-transient provider error is not retried or
            # rerouted ("don't mask real bugs"), but once no later step is
            # left it surfaces as ChainExhaustedError so only this one role
            # degrades instead of the whole run (eo/executor.py).
            if is_last:
                raise ChainExhaustedError(
                    f"[{agent_name}] {label} failed with a non-retryable error and no "
                    f"later chain step is available to reroute to. Last error: {_hard_exc}"
                ) from _hard_exc
            raise
    return "next-step", "", accumulated_text, continuations_used, last_exc


def _walk_chain_once(system_prompt: str, user_content: str, chain: list, agent_name: str,
                      session_id, tier, path, domain, allow_continuation: bool) -> "tuple[str, str, str, int, object]":
    """One full pass over `chain`, the loop body generate_text() runs.

    Returns (action, full_text, accumulated_text, continuations_used, last_exc):
      "return"    -- full_text is a finished answer.
      "exhausted" -- every step was tried and failed, or was skipped (retired
                     provider, no key in the pool, pool busy), and none
                     produced a finished answer. accumulated_text may still
                     hold truncated partial output; the caller decides.
    """
    last_exc = None
    accumulated_text = ""   # partial output carried across a "length" truncation handoff
    continuations_used = 0
    _original_user_content = user_content

    for i, step in enumerate(chain):
        step = _step_with_effort(step, session_id)  # PV-08: effort from the run mode (a copy)
        provider = step["provider"]
        model = step["model"]
        is_last = i == len(chain) - 1
        # A shrink of the prompt is scoped to retries in place on ONE step:
        # every step starts from the original prompt.
        user_content = _original_user_content

        if _skip_retired_provider(provider, model, agent_name):
            continue
        getter = {
            "groq": _get_groq, "gemini": _get_gemini,
            "anthropic": _get_anthropic,  # PV-02
        }.get(provider)
        if getter is None:
            raise ValueError(f"[{agent_name}] Unknown provider '{provider}' in chain.")

        pool = _pool_for_step(step)
        key = step.get("key_env")   # a preferred-key hint for the balancer, nothing more
        timeout = step.get("timeout")
        label = f"{provider}:{model}"
        _max_tok = _max_tokens_for(provider, model, step)  # Root Cause A fix

        # PV-02: an Anthropic step goes to its own native function; effort and
        # json_mode come from the step. PV-08: the same resolved effort for
        # the OpenAI-shaped providers (Groq gpt-oss, Gemini).
        _anthropic_effort_for_step = _anthropic_effort(step)
        _anthropic_json_mode = bool(step.get("json_mode", False))
        _openai_effort = _valid_step_effort(step, provider)

        def _call_fn(client, prompt_for_step, _max_tokens=None, _model=model, _mt=_max_tok,
                     _provider=provider, _effort=_openai_effort, _label=label):
            active_mt = _max_tokens if _max_tokens is not None else _mt
            if _provider == "anthropic":
                try:
                    return _call_anthropic_step(client, _model, system_prompt, prompt_for_step,
                                                max_tokens=active_mt,
                                                effort=_anthropic_effort_for_step,
                                                json_mode=_anthropic_json_mode)
                except _EmptyReasoningBudgetError:
                    _retry_mt = active_mt * 4
                    _cap = _catalog_max_output_tokens(_provider, _model)
                    if _cap:
                        _retry_mt = min(_retry_mt, _cap)
                    print(f"  [{agent_name}] {_label} returned empty text "
                          f"(thinking used the whole budget) — retrying once with "
                          f"max_tokens={_retry_mt} instead of {active_mt}.")
                    return _call_anthropic_step(client, _model, system_prompt, prompt_for_step,
                                                max_tokens=_retry_mt,
                                                effort=_anthropic_effort_for_step,
                                                json_mode=_anthropic_json_mode)
            try:
                return _call_step(client, _model, system_prompt, prompt_for_step,
                                   max_tokens=active_mt, provider=_provider,
                                   reasoning_effort=_effort)
            except _EmptyReasoningBudgetError:
                # The whole budget went to hidden reasoning and nothing is
                # left for visible output. Retry this SAME step once with a
                # larger budget (capped at the model's real output limit)
                # rather than letting an empty string reach the caller.
                _retry_mt = active_mt * 4
                _cap = _catalog_max_output_tokens(_provider, _model)
                if _cap:
                    _retry_mt = min(_retry_mt, _cap)
                print(f"  [{agent_name}] {_label} returned empty text "
                      f"(reasoning burned the budget) — retrying once with "
                      f"max_tokens={_retry_mt} instead of {active_mt}.")
                return _call_step(client, _model, system_prompt, prompt_for_step,
                                   max_tokens=_retry_mt, provider=_provider,
                                   reasoning_effort=_effort)

        _action, full_text, accumulated_text, continuations_used, _step_exc = \
            _run_chain_step(chain, i, is_last, provider, model, key, label,
                             system_prompt, user_content, accumulated_text,
                             continuations_used, allow_continuation, agent_name,
                             session_id, tier, path, domain, _call_fn,
                             max_tokens=_max_tok, pool=pool, timeout=timeout)
        if _step_exc is not None:
            last_exc = _step_exc
        if _action == "return":
            return "return", full_text, accumulated_text, continuations_used, last_exc

    return "exhausted", "", accumulated_text, continuations_used, last_exc


def generate_text(system_prompt: str, user_content: str, chain: list, agent_name: str = "Agent",
                   session_id: str = None, tier: int = None, path: str = None,
                   domain: str = None, allow_continuation: bool = True) -> str:
    """
    Walks `chain` in order. Each step is a dict:
        {"provider": "groq"|"gemini"|"anthropic", "model": "...",
         "key_env": "..." (optional), "pool": "..." (optional)}
    The key a step calls with is leased from its key pool by the balancer
    (utils/key_balancer.py); "key_env" is only a hint of which key to prefer.
    A step naming a retired provider is skipped with one warning.

    Moves to the next step on a transient provider error (rate limit, 5xx,
    timeout, auth or billing failure of every key) or when the pool has no
    free key in time. Raises immediately on anything else (bad prompt, ...)
    so real bugs don't get masked as "well, try the next provider." The retry
    policy lives in _handle_transient_error().

    session_id/tier/path (Stage 6, Part 6.7; Part 27 §1): if given, logs
    this call's token usage to Upstash and fires a usage_update event so
    a connected frontend can render the quota dashboard live. Leaving
    session_id unset keeps this function's behavior identical to before
    Stage 6 step 6 -- emit_event's own no-op-on-None handles the rest.

    `tier` (int, 0-3) and `path` (str, "instant"/"direct"/"fixed"/
    "adaptive") are two distinct labels, not two names for the same thing.
    Pass whichever one your call site actually has; both are forwarded to
    log_usage() and included in the usage_update payload.

    `domain` (Part 2 §2.6, optional): the classification domain this call
    belongs to (e.g. "coding", "simulate"). Purely forwarded to log_usage()
    for the per-project/per-section usage breakdown. workspace_id is never a
    parameter here -- log_usage() derives it from session_id on its own.

    Fix C (reliability guide, §3 "Fix C", item 1 -- truncation handoff):
    if a step's response comes back with finish_reason == "length" (the
    provider stopped because it hit max_tokens, not because it errored),
    that partial text is real output, not a failure. This walks to the next
    step with a continuation prompt (see _continuation_prompt() above) built
    from the partial text, and stitches the pieces together, capped at
    _MAX_CONTINUATIONS additional hops. If the chain runs out (or the cap is
    hit) while still truncated, the accumulated partial text is returned.

    Raises ChainExhaustedError if every step in the chain is exhausted or
    unusable AND no partial output was ever produced.

    `allow_continuation` (default True): set this False for single-shot
    structured-output calls (e.g. a "respond with ONLY JSON" classifier)
    where Fix C's continuation prompt is the wrong tool. With
    allow_continuation=False, a "length" truncation is treated like a
    transient error: the partial text is discarded and the *original*
    prompt is retried fresh, with a full token budget, on the next step.

    One pass over the chain only: waiting for a better moment is the
    balancer's job (inside each step's acquire), not a second walk.
    """
    _action, full_text, accumulated_text, continuations_used, last_exc = \
        _walk_chain_once(system_prompt, user_content, chain, agent_name,
                          session_id, tier, path, domain, allow_continuation)
    if _action == "return":
        return full_text

    if accumulated_text:
        # Fix C: the chain ran out (or hit _MAX_CONTINUATIONS) while a prior
        # step's output was still truncated -- that text was genuinely
        # generated and paid for, so hand it back instead of raising.
        print(f"  [{agent_name}] chain exhausted while still truncated -- "
              f"returning {len(accumulated_text)} chars of partial output "
              f"instead of discarding it.")
        return accumulated_text

    # The genuine "tried everything, nothing worked" terminal case.
    # ChainExhaustedError, not a bare RuntimeError, so eo/executor.py's
    # role-level catch can degrade this specific outcome gracefully.
    raise ChainExhaustedError(
        f"[{agent_name}] All providers in fallback chain exhausted or unavailable. "
        f"Last error: {last_exc}"
    )


async def _walk_chain_once_stream(system_prompt: str, user_content: str, chain: list,
                                   agent_name: str, session_id, tier, path, domain,
                                   outcome: dict):
    """Streaming twin of _walk_chain_once(): one full pass over `chain`. An
    async GENERATOR that yields chunks straight through to the caller as they
    arrive. Python has no `return <value>` in an async generator, so the
    caller passes a mutable `outcome` dict that is filled in before the
    generator stops:
      outcome["exhausted"] -- False if some step produced real output this
                              pass; True if every step was tried (or skipped)
                              and none streamed anything.
      outcome["last_exc"]  -- the last classified failure, for the terminal
                              error message.
    A mid-stream failure (RuntimeError, once a chunk was already yielded) or a
    non-transient pre-chunk failure (RuntimeError) propagates straight out of
    this generator, as before.

    SCOPE -- read before wiring another chain into this:

    1. Providers: groq, gemini and anthropic (the OpenAI-shaped clients and the
       native Anthropic stream). A step naming a retired provider is skipped.

    2. The retry policy (_handle_transient_error()) applies only BEFORE the
       first chunk of a step has been yielded. Once one chunk has gone out the
       caller has already started rendering partial text, so a failure then
       stops the stream and raises instead of restarting the answer.

    3. Fix C (truncation continuation) is NOT implemented here: doing it
       mid-stream would show the caller a pause while a second provider is
       prompted. finish_reason is still checked and logged.

    4. stream_options={"include_usage": True} gets a final usage-only chunk
       out of a streamed response, so _log_usage() sees real numbers. If an
       SDK rejects the kwarg the call is retried once without it.
       _probe_usage_shape() logs a loud [USAGE-PROBE] line for every groq
       streamed step so the usage shape can be spot-checked from real logs.

    5. Tracing: one Langfuse generation span per attempt, opened right after
       the client is resolved, kept open across the stream, closed exactly
       once via _end_traced_generation() (done branch or error branch).

    6. The provider clients are synchronous SDKs, so the blocking iteration
       runs in a worker thread (asyncio.to_thread) and chunks come back over
       an asyncio.Queue. The balancer's acquire() and the retry handler also
       block, so they run in worker threads too.

    7. The key lease is held for the WHOLE stream and released in a finally
       (which also covers the caller abandoning the generator). A retry
       decision, and the sleep it may involve, happens only AFTER the lease
       was released.

    8. Empty-budget guard: a groq/gemini/anthropic step that ends with
       finish_reason == "length" before yielding any text (the whole budget
       went to hidden reasoning) falls through to the NEXT step, since
       nothing has reached the caller yet.

    Yields: str delta-text chunks only (api/routes/tasks.py wraps each chunk
    in its own `data: {...}` envelope).

    Raises RuntimeError if a step fails mid-stream or with a non-transient
    error; callers should treat a mid-stream failure as "the answer the user
    is already seeing stopped early," not as a clean failure to retry.
    """
    loop = asyncio.get_event_loop()
    last_exc = None
    settings = key_balancer.get_balancer().settings

    for i, step in enumerate(chain):
        step = _step_with_effort(step, session_id)  # PV-08: effort from the run mode (a copy)
        provider = step["provider"]
        model = step["model"]
        is_last = i == len(chain) - 1

        if _skip_retired_provider(provider, model, agent_name):
            continue
        if provider not in _PROVIDER_DEFAULT_POOL:
            raise ValueError(f"[{agent_name}] Unknown provider '{provider}' in chain.")

        pool = _pool_for_step(step)
        key = step.get("key_env")   # a preferred-key hint for the balancer, nothing more
        timeout = step.get("timeout")
        label = f"{provider}:{model}"
        state = _StepState()
        step_user_content = user_content   # a shrink is scoped to this step
        current_max_tokens = None          # None: resolve from the step; else a shrunk value

        while True:   # attempts on THIS step
            est_in = _estimate_tokens_for_call(system_prompt, step_user_content)
            base_max = (current_max_tokens if current_max_tokens is not None
                        else _max_tokens_for(provider, model, step))
            stream_max_tokens = _fit_max_tokens_to_pool(pool, est_in, base_max)
            base_wait = settings.acquire_wait_last_s if is_last else settings.acquire_wait_s
            max_wait = max(base_wait, state.next_wait_s or 0.0)
            state.next_wait_s = None
            try:
                lease = await asyncio.to_thread(
                    key_balancer.acquire, pool, (est_in, stream_max_tokens or 0),
                    preferred=key, session_id=session_id, max_wait_s=max_wait)
            except key_balancer.PoolHasNoKeys as exc:
                print(f"  [{agent_name}] {label} skipped — pool {pool} has no configured key.")
                last_exc = exc
                break
            except key_balancer.PoolBusy as exc:
                print(f"  [{agent_name}] {label} skipped — pool {pool} busy ({exc.reason}).")
                last_exc = exc
                _record_ledger_event(session_id, "reroute")
                break

            # The lease is released in the finally below, whatever happens:
            # a finished stream, an error, or the caller closing the generator.
            _rel = {"outcome": "cancelled", "actual": None, "retry_after": None}
            started = False
            pending_exc = None
            try:
                client = _client_for(provider, lease.key_env, timeout)
                if client is None:
                    print(f"  [{agent_name}] {label} skipped — {lease.key_env} not set.")
                    _rel.update(outcome="ok", actual=(0, 0))
                    break
                _traced = _traced_generation(label, model, system_prompt, step_user_content,
                                              agent_name, session_id, tier, path, domain)
                _stream_text_parts = []  # so the span gets the full output, not just the last delta
                chunk_queue: asyncio.Queue = asyncio.Queue()

                def _run_stream_sync(client=client, model=model, provider=provider,
                                      prompt=step_user_content, max_tokens=stream_max_tokens):
                    """Runs in a worker thread (blocking SDK iteration). Pushes
                    ("chunk", text) / ("done", (usage, finish_reason)) /
                    ("error", exc) onto chunk_queue via call_soon_threadsafe so
                    the async side can await it safely."""
                    if provider == "anthropic":
                        # PV-02: native Anthropic stream (messages.stream()); same
                        # queue protocol as the OpenAI-shaped path below. usage
                        # comes from the final message.
                        try:
                            _a_usage, _a_finish = _stream_anthropic_step(
                                client, model, system_prompt, prompt, max_tokens,
                                _anthropic_effort(step), bool(step.get("json_mode", False)),
                                lambda _delta: loop.call_soon_threadsafe(
                                    chunk_queue.put_nowait, ("chunk", _delta)))
                            loop.call_soon_threadsafe(chunk_queue.put_nowait, ("done", (_a_usage, _a_finish)))
                        except Exception as exc:
                            loop.call_soon_threadsafe(chunk_queue.put_nowait, ("error", exc))
                        return
                    create_kwargs = dict(
                        model=model,
                        messages=[
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": prompt},
                        ],
                        max_tokens=max_tokens,
                        stream=True,
                    )
                    # PV-08: a resolved effort (Groq gpt-oss, Gemini) goes out
                    # on the streaming path too; {} outside the effort scheme.
                    create_kwargs.update(_openai_shaped_effort_kwargs(
                        provider, model, _valid_step_effort(step, provider)))
                    try:
                        try:
                            response_stream = client.chat.completions.create(
                                **create_kwargs,
                                stream_options={"include_usage": True},
                            )
                        except TypeError:
                            # See point 4: retry once without stream_options;
                            # usage is then None for this call.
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
                    except Exception as exc:
                        # Transient or not, surfaced through the queue so the
                        # consumer never hangs; the consumer decides.
                        loop.call_soon_threadsafe(chunk_queue.put_nowait, ("error", exc))

                _stream_call_start = time.perf_counter()
                stream_task = asyncio.ensure_future(asyncio.to_thread(_run_stream_sync))

                while True:
                    kind, payload = await chunk_queue.get()
                    if kind == "chunk":
                        started = True
                        _stream_text_parts.append(payload)
                        yield payload
                    elif kind == "done":
                        usage, finish_reason = payload
                        _rel.update(outcome="ok", actual=_balancer_actual_tokens(usage))
                        _stream_elapsed_ms = (time.perf_counter() - _stream_call_start) * 1000
                        _end_traced_generation(_traced, agent_name, label,
                                                "".join(_stream_text_parts), usage, finish_reason)
                        _probe_usage_shape(provider, model, usage, agent_name)
                        _log_usage(provider, lease.key_env, usage, session_id, tier, path, agent_name,
                                   domain=domain, model=model)
                        _record_call_log(provider=provider, model=model, key_id=lease.key_env,
                                          agent_name=agent_name, session_id=session_id, tier=tier,
                                          path=path, domain=domain, usage=usage,
                                          elapsed_ms=_stream_elapsed_ms, finish_reason=finish_reason)
                        _record_usage_ledger(provider=provider, model=model, agent_name=agent_name,
                                              session_id=session_id, usage=usage)
                        if finish_reason == "length":
                            print(f"  [{agent_name}] {label} truncated (finish_reason=length) "
                                  f"mid-stream -- Fix C continuation is NOT implemented for "
                                  f"streaming (see docstring point 3); stream ends here.")
                        await stream_task
                        if (provider in _EMPTY_REASONING_GUARD_PROVIDERS + ("anthropic",)
                                and not started and finish_reason == "length"):
                            # Point 8: nothing was streamed and the budget is
                            # gone -- still safe to fall through to the next step.
                            print(f"  [{agent_name}] {label} yielded no output before "
                                  f"exhausting its budget (reasoning-token burn) -- "
                                  f"falling back to next in chain instead of ending "
                                  f"the stream empty.")
                            break
                        outcome["exhausted"] = False
                        return
                    else:  # "error"
                        last_exc = payload
                        _rel["outcome"], _rel["actual"], _rel["retry_after"] = _lease_outcome_for(payload)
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
                            pending_exc = payload
                            break
                        # Non-transient and nothing streamed yet -- still a
                        # real bug, don't mask it by falling through.
                        raise RuntimeError(f"[{agent_name}] {label} failed: {last_exc}") from last_exc
            finally:
                if _rel["outcome"] == "cancelled" and not started:
                    _rel["actual"] = (0, 0)
                _release_lease(lease, _rel["outcome"], _rel["actual"], _rel["retry_after"])

            if pending_exc is None:
                break   # skipped step or empty-budget fall-through: next step
            # The lease is released: now it is safe to decide, and to sleep.
            print(f"  [{agent_name}] {label} failed before first chunk "
                  f"({pending_exc.__class__.__name__}).")
            (_action, step_user_content, _unused_text, current_max_tokens) = await asyncio.to_thread(
                _handle_transient_error,
                pending_exc, provider, lease.key_env, model, pool, chain, i, is_last, label,
                agent_name, system_prompt, step_user_content, step_user_content, "", state,
                session_id, stream_max_tokens)
            if _action == "retry-in-place":
                continue
            break   # "next-step" -- and "raise" too: a stream falls through to the next step

    # Every step in `chain` was tried (or skipped) this pass and none produced
    # any streamed output. Report back; stream_completion() raises.
    outcome["exhausted"] = True
    outcome["last_exc"] = last_exc


async def stream_completion(system_prompt: str, user_content: str, chain: list,
                             agent_name: str = "Agent", session_id: str = None,
                             tier=None, path=None, domain=None):
    """
    CO5 patch 2 -- streaming twin of generate_text() above. Built for
    agents/output_organizer.py's organize_final_answer_stream(), which
    imports this by name; see that function's docstring for the caller side
    of this contract. The per-step walk lives in _walk_chain_once_stream();
    see its docstring for the SCOPE notes (retry boundary, Fix C gap,
    tracing, key leases); this docstring covers this function's own public
    contract.

    One pass over the chain only: waiting for a free key is the balancer's job
    inside each step's acquire, not a second walk.

    Yields: str delta-text chunks only (not raw SSE payloads/JSON --
    api/routes/tasks.py's endpoint layer, CO5 step 3, is what wraps each
    chunk in its own `data: {...}` envelope).

    Raises ChainExhaustedError if every attempted step fails before yielding
    anything. Raises RuntimeError mid-stream (see _walk_chain_once_stream()'s
    docstring point 2) if a step fails after it already yielded real text --
    callers should treat that as "the answer the user is already seeing
    stopped early," not as a clean failure they can silently retry.
    """
    outcome = {"exhausted": False, "last_exc": None}
    async for chunk in _walk_chain_once_stream(system_prompt, user_content, chain, agent_name,
                                                session_id, tier, path, domain, outcome):
        yield chunk
    if not outcome["exhausted"]:
        return

    # The streaming twin of generate_text()'s terminal raise: every provider
    # tried, none produced any streamed output. ChainExhaustedError on
    # purpose; the two RuntimeErrors _walk_chain_once_stream() can still raise
    # directly (mid-stream failure, non-transient pre-chunk failure) are
    # deliberately plain RuntimeError and never reach this point.
    raise ChainExhaustedError(
        f"[{agent_name}] All providers in fallback chain exhausted or unavailable "
        f"before any streamed output. Last error: {outcome['last_exc']}"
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