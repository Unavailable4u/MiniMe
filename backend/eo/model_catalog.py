"""
eo/model_catalog.py -- PV-01 of the provider consolidation
(provider_consolidation_guide.md, sections 2, 4.1, 4.5, Appendix B).

The ONE place that names a model, a provider, a key pool, a preferred order
of models, a reasoning-effort level or a production key variable. After
PV-11 no other module writes any of those.

Pure data and pure functions. This module imports only the standard library.
It must NEVER import utils.llm_client, eo.registry or eo.dynamic_chain: those
modules will import this one (PV-09 onward), so doing it the other way round
would create an import cycle.

Imported today only by utils/llm_client.py (PV-02: `api_key()` for the Anthropic
client and the catalog's max_output_tokens as the Anthropic output ceiling) and by
its own unit test. The registry and the chain builders follow in PV-09 and PV-10.

Key rules (guide section 6):
  * No key VALUE appears here or in git. Only variable NAMES.
  * `api_key()` and `pool_keys()` are the only readers of key variables.
  * Exact model IDs. No aliases, no "-latest", no "openrouter/free".
  * A slot is a PREFERRED order, never a pin: every slot's chain ends with
    every other model in the catalog (the "tail rule", PD-11).
  * Unknown ROLES never raise (they run on the `work` slot with one warning).
    Unknown key names, slots, pools and models DO raise KeyError, because
    those are typos, not run-time variation.
"""
from __future__ import annotations

import logging
import os
import re

_logger = logging.getLogger("eo.model_catalog")

# ---------------------------------------------------------------------------
# Providers
# ---------------------------------------------------------------------------
# kind "openai_compat": called through an OpenAI-shaped client (generic path
#   in llm_client.py, PD-10). kind "anthropic": native `anthropic` SDK (PD-2,
#   PV-02). kind "search": not a chat provider (PD-7, PV-05).
#
# base_url values:
#   gemini -- copied from GEMINI_BASE_URL in utils/llm_client.py (a unit test
#     keeps the two equal).
#   groq   -- `_get_groq()` in llm_client.py builds `Groq(api_key=...)` with NO
#     base_url, so there was nothing to copy. This is the groq SDK's own
#     default (groq 1.5.0), pinned by a unit test. The native Groq SDK stays
#     the client for now; the URL is recorded so a future OpenAI-shaped client
#     can use `<base_url>/openai/v1`.
PROVIDERS = {
    "groq": {"kind": "openai_compat", "base_url": "https://api.groq.com"},
    "gemini": {
        "kind": "openai_compat",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
    },
    "anthropic": {"kind": "anthropic"},
    "perplexity": {"kind": "search"},
}

# ---------------------------------------------------------------------------
# Key pools (guide 4.1). One key per ORGANISATION (Groq, Anthropic) or Google
# Cloud PROJECT (Gemini); the pool grows by adding the next number, no code
# change. Dev/eval/CI use one free-tier key per provider (MINIME_USE_DEV_KEYS).
# ---------------------------------------------------------------------------
#
# `strengths` (PV-09) is copied into every account entry that eo/registry.py
# builds from the pool, so the Panel and the worker pools can still read a short
# description of what an account is good at. UNVERIFIED: nothing here was
# measured on these four models. The values follow the slot each pool serves
# first (guide 4.1: fast, work, code, long) and replace the strengths of the
# retired free-tier accounts. Replace them with eval results in PV-19.
POOLS = {
    "groq-120b": {
        "provider": "groq",
        "key_prefix": "PROD_GROQ_120B_KEY_",
        "dev_key_env": "DEV_GROQ_API_KEY",
        "strengths": ["general reasoning", "research, writing and analysis"],  # UNVERIFIED
    },
    "groq-20b": {
        "provider": "groq",
        "key_prefix": "PROD_GROQ_20B_KEY_",
        "dev_key_env": "DEV_GROQ_API_KEY",
        "strengths": ["fast direct answers", "classification, formatting and lookups"],  # UNVERIFIED
    },
    "gemini": {
        "provider": "gemini",
        "key_prefix": "PROD_GEMINI_KEY_",
        "dev_key_env": "DEV_GEMINI_API_KEY",
        "strengths": ["long context", "summaries and extraction"],  # UNVERIFIED
    },
    "anthropic": {
        "provider": "anthropic",
        "key_prefix": "PROD_ANTHROPIC_KEY_",
        "dev_key_env": "DEV_ANTHROPIC_API_KEY",
        "strengths": ["code generation", "code review"],  # UNVERIFIED
    },
}

PERPLEXITY_KEY_ENV = "PERPLEXITY_API_KEY"
USE_DEV_KEYS_ENV = "MINIME_USE_DEV_KEYS"

# ---------------------------------------------------------------------------
# Models (PD-1). The insertion order below is the FIXED order used for the
# tail rule, so do not reorder it casually.
#
# max_output_tokens / context_window sources, read 2026-12-10:
#   gpt-oss-120b   console.groq.com/docs/model/openai/gpt-oss-120b
#                  (context 131,072; max output 65,536; JSON Object Mode and
#                  JSON Schema Mode listed). The fetch tool served a stored
#                  copy dated 2026-12-08.
#   gpt-oss-20b    console.groq.com/docs/model/openai/gpt-oss-20b (same figures)
#   haiku-5-5      platform.claude.com/docs/en/models/haiku-5-5/overview
#                  (1M context; max output "128K tokens"; model ID
#                  claude-haiku-5-5).
#   gemini-3-1-flash-lite
#                  ai.google.dev/gemini-api/docs/models/gemini-3.1-flash-lite
#                  (stable, not preview; input 1,048,576; output 65,536).
#                  Stored copy dated 2026-11-02.
#
# supports_json_mode means: the model accepts the OpenAI-shaped
# `response_format={"type": "json_object"}`. Today only the Cloudflare REST
# path in llm_client.py sends it (for a step with "json_mode": True); the
# OpenAI-shaped _call_step() used for Groq and Gemini does not send it at all
# (checked in PV-02). The native Anthropic path has no such parameter: PV-02
# adds one system line instead ("Respond with one JSON object and nothing else.").
# ---------------------------------------------------------------------------
MODELS = {
    "gpt-oss-120b": {
        "provider": "groq",
        "pool": "groq-120b",
        "id": "openai/gpt-oss-120b",
        "max_output_tokens": 65_536,
        "context_window": 131_072,
        "supports_json_mode": True,
    },
    "gpt-oss-20b": {
        "provider": "groq",
        "pool": "groq-20b",
        "id": "openai/gpt-oss-20b",
        "max_output_tokens": 65_536,
        "context_window": 131_072,
        "supports_json_mode": True,
    },
    "haiku-5-5": {
        "provider": "anthropic",
        "pool": "anthropic",
        "id": "claude-haiku-5-5",
        # The page says "128K tokens"; the exact count is UNVERIFIED, so this
        # is the conservative reading (128,000), not 131,072.
        "max_output_tokens": 128_000,
        "context_window": 1_000_000,
        "supports_json_mode": False,
    },
    "gemini-3-1-flash-lite": {
        "provider": "gemini",
        "pool": "gemini",
        "id": "gemini-3.1-flash-lite",
        "max_output_tokens": 65_536,
        "context_window": 1_048_576,
        # UNVERIFIED: Google's page confirms structured outputs through the
        # native API (response_mime_type); it does not mention the OpenAI-
        # compatible `response_format` json_object. llm_client.py's
        # _call_step() does not send it to Gemini today (PV-02 checked), so
        # nothing relies on this flag yet; verify it before a later patch does.
        "supports_json_mode": True,
    },
}

# ---------------------------------------------------------------------------
# Slots (guide 4.1): a PREFERRED order of MODELS keys, never a pin.
# The vote slots rotate so each of the three families is first for its own
# letter; the remaining models (including gpt-oss-20b) follow via the tail.
# ---------------------------------------------------------------------------
SLOTS = {
    "fast": ["gpt-oss-20b", "gemini-3-1-flash-lite", "gpt-oss-120b"],
    "work": ["gpt-oss-120b", "haiku-5-5", "gemini-3-1-flash-lite"],
    "code": ["haiku-5-5", "gpt-oss-120b", "gemini-3-1-flash-lite"],
    # Chosen by prompt size (LONG_PROMPT_EST_TOKENS). gpt-oss-120b is only
    # usable when the prompt fits its context_window; that check is made at
    # chain-build time (PV-10), not here.
    "long": ["gemini-3-1-flash-lite", "gpt-oss-120b"],
    "vote-a": ["gpt-oss-120b", "haiku-5-5", "gemini-3-1-flash-lite"],
    "vote-b": ["haiku-5-5", "gemini-3-1-flash-lite", "gpt-oss-120b"],
    "vote-c": ["gemini-3-1-flash-lite", "gpt-oss-120b", "haiku-5-5"],
}
DEFAULT_SLOT = "work"

# Over this many ESTIMATED prompt tokens a call goes to the `long` slot (guide
# 4.3: Haiku 5.5 counts ~30% more tokens than the repo's character-ratio
# estimate). Re-calibrate in PV-19 from logged input_tokens.
LONG_PROMPT_EST_TOKENS = 75_000
# Haiku 5.5 bills the WHOLE request at the higher rate above this many prompt
# tokens, and cache reads and writes count toward it (guide 4.3).
ANTHROPIC_PROMPT_BILLING_THRESHOLD = 100_000

# Role name -> slot. PV-11 fills it as it moves each agent off its hardcoded
# chain (one batch per commit, guide PV-11). Roles missing here run on
# DEFAULT_SLOT with one warning.
ROLE_TO_SLOT: dict = {
    # PV-11a, intake and routing
    "sga": "fast",
    "inspector": "fast",
    "responder": "fast",
    "prompt_writer": "fast",
    "prompt_writer_lean": "fast",
    "output_organizer": "fast",
    "fact_summarizer": "fast",
    "idea_planner": "work",
    "panel_member_b": "work",
    "panel_member_c": "work",
    "panel_brief_writer": "work",
    # PV-11b, research, writing, analysis
    "report_writer": "work",
    "documentation_agent": "work",
    "dataset_analyst": "work",
    "structure_architect": "work",
    "content_writer": "work",
    "extraction_table_builder": "work",
    "note_table_builder": "work",
    "correction_locator": "work",
    "source_manager": "work",
    "source_planner_lean": "work",
    "source_quality_flagger": "fast",
    "overlapping_checker": "fast",
    # PV-11c, code
    "code_writer_lean": "code",
    "implementer": "code",
    "test_writer": "code",
    "fixer": "code",
    "deploy_config_writer": "code",
    "verifier": "code",
    "reviewer_fixer_lean": "code",
    "security_reviewer": "code",
    "performance_reviewer": "code",
    "dependency_mapper": "code",
    # PV-11d, hardware. hardware_speccer is on work, not fast: its parts list
    # and wiring are large strict-JSON answers (it is the sibling of the
    # diagrammers, which are on work). The estimators and the price extractor
    # each give one short answer.
    "part_price_finder": "fast",
    "hardware_speccer": "work",
    "mech_mass": "fast",
    "mech_motion": "fast",
    "mech_thermal": "fast",
    "mech_primitive": "fast",
    "mech_section": "fast",
    "mech_subsection": "fast",
    # PV-11e, memory, graph, skills and diagrams. The two diagrammers once
    # crashed on a one-entry chain; they get the work slot and the full tail.
    # knowledge_graph has no entry: it makes no model call (it embeds and
    # writes), so there is no chain to build.
    "architecture_diagrammer": "work",
    "schema_diagrammer": "work",
    "skill_library": "work",
}

# ---------------------------------------------------------------------------
# Reasoning effort (guide 4.5). Data and pure functions. PV-08 wired it into
# utils/llm_client.py (a step that carries `effort_class` gets its effort from
# the run mode, see eo/run_settings.py).
# ---------------------------------------------------------------------------
RUN_MODES = ("fast", "simple", "auto", "expert", "beast")
DEFAULT_RUN_MODE = "auto"  # a call made outside any run has no mode
EFFORT_CLASSES = ("light", "standard", "heavy")
EFFORT_LEVELS = ("min", "low", "medium", "high")

# Starting values, to be tuned with the evals in PV-19.
EFFORT_TABLE = {
    "fast":   {"light": "min",    "standard": "min",    "heavy": "low"},
    "simple": {"light": "min",    "standard": "low",    "heavy": "low"},
    "auto":   {"light": "low",    "standard": "low",    "heavy": "medium"},
    "expert": {"light": "low",    "standard": "medium", "heavy": "high"},
    "beast":  {"light": "medium", "standard": "high",   "heavy": "high"},
}

# The class of a role follows its slot unless ROLE_EFFORT_CLASS overrides it.
SLOT_EFFORT_CLASS = {
    "fast": "light",
    "work": "standard",
    "long": "standard",
    "code": "heavy",
    "vote-a": "heavy",
    "vote-b": "heavy",
    "vote-c": "heavy",
}
# Overrides by role name. The guide marks eo/panel.py `heavy` ("plan quality
# decides the whole run"). The Panel's calls are still labelled with free-form
# agent_name strings ("EO Panel (<label>)"), but since PV-11a each one is built
# from a real role key, which is what this table is keyed by.
ROLE_EFFORT_CLASS: dict = {
    "panel_member_b": "heavy",
    "panel_member_c": "heavy",
    "panel_brief_writer": "heavy",
}

# Abstract level -> the provider's own parameter value (guide 4.5).
# Groq's gpt-oss accepts only low/medium/high (there is no "none"); Gemini
# 3.x cannot switch thinking off, its lowest level is "minimal"; Haiku 5.5
# takes low/medium/high through output_config={"effort": ...}.
EFFORT_PARAM = {
    "groq":      {"min": "low",     "low": "low", "medium": "medium", "high": "high"},
    "anthropic": {"min": "low",     "low": "low", "medium": "medium", "high": "high"},
    "gemini":    {"min": "minimal", "low": "low", "medium": "medium", "high": "high"},
}

# Extra output budget (tokens) a call needs for hidden reasoning, by abstract
# level. Reasoning tokens are billed as output and come out of max_tokens, so
# without this room a medium/high call can end with an empty answer
# (llm_client._EmptyReasoningBudgetError). Added to the caller's max_tokens for
# the three catalog model families that take an effort parameter, capped at the
# model's max_output_tokens. PV-08 (guide 4.5). STARTING GUESSES: PV-19
# measures the real reasoning tokens per level and corrects these four.
REASONING_HEADROOM = {"min": 0, "low": 512, "medium": 2048, "high": 6144}

# ---------------------------------------------------------------------------
# Warn-once bookkeeping (a hot loop must not flood the log)
# ---------------------------------------------------------------------------
_WARNED: set = set()


def _warn_once(key, message, *args) -> None:
    key = repr(key)
    if key in _WARNED:
        return
    _WARNED.add(key)
    _logger.warning(message, *args)


# ---------------------------------------------------------------------------
# Slots and chains
# ---------------------------------------------------------------------------

def tail_models(slot: str) -> list:
    """Every catalog model that is NOT in the slot's own list, in the fixed
    order of MODELS. This is the tail rule (PD-11): after a slot's own
    models, every other model follows as a last resort. KeyError on a slot
    that does not exist."""
    own = SLOTS[slot]
    return [key for key in MODELS if key not in own]


def slot_for_role(role) -> str:
    """The slot a role runs on. An unknown role (or anything that is not a
    string) returns DEFAULT_SLOT and logs ONE warning per distinct role; it
    never raises (PD-11)."""
    slot = ROLE_TO_SLOT.get(role) if isinstance(role, str) else None
    if slot in SLOTS:
        return slot
    _warn_once(("role", role), "model_catalog: role %r has no slot; using %r", role, DEFAULT_SLOT)
    return DEFAULT_SLOT


def effort_class(slot: str, role=None) -> str:
    """`light`, `standard` or `heavy` for a call: the role's override if it
    has one, otherwise the class of its slot."""
    override = ROLE_EFFORT_CLASS.get(role) if isinstance(role, str) else None
    if override in EFFORT_CLASSES:
        return override
    return SLOT_EFFORT_CLASS[slot]


def effort_level(mode, role_class: str) -> str:
    """Abstract level (`min`/`low`/`medium`/`high`) for a run mode and an
    effort class. An unknown or missing mode uses DEFAULT_RUN_MODE; an
    unknown class uses `standard`. Never raises: a call outside a run must
    still get a sane level."""
    name = mode.strip().lower() if isinstance(mode, str) else ""
    row = EFFORT_TABLE.get(name)
    if row is None:
        if name:
            _warn_once(("mode", name), "model_catalog: unknown run mode %r; using %r", name, DEFAULT_RUN_MODE)
        row = EFFORT_TABLE[DEFAULT_RUN_MODE]
    return row.get(role_class, row["standard"])


def effort_value(level: str, model_key: str) -> str:
    """The provider's own parameter value for an abstract level on a model,
    e.g. ("min", "gemini-3-1-flash-lite") -> "minimal". KeyError on an
    unknown level or model: both come from this module's own tables."""
    return EFFORT_PARAM[MODELS[model_key]["provider"]][level]


def model_key_for(provider, model_id):
    """The MODELS key of a (provider, model id) pair, e.g. ("groq",
    "openai/gpt-oss-120b") -> "gpt-oss-120b", or None for a model the catalog
    does not know. Never raises: a chain step can name any model."""
    for key, spec in MODELS.items():
        if spec["provider"] == provider and spec["id"] == model_id:
            return key
    return None


def effort_values(provider) -> tuple:
    """The parameter values the provider accepts, e.g. ("minimal", "low",
    "medium", "high") for gemini; an empty tuple for a provider that takes no
    effort parameter. Never raises."""
    table = EFFORT_PARAM.get(provider) if isinstance(provider, str) else None
    if not table:
        return ()
    seen = []
    for value in table.values():
        if value not in seen:
            seen.append(value)
    return tuple(seen)


def level_for_value(provider, value):
    """The abstract level a provider's own effort value stands for, for a step
    that carries an explicit value and no level: the LOWEST level that maps to
    it ("low" on Groq or Anthropic, whose lowest value it is, is `min`; on
    Gemini it is `low`). None for an unknown provider or value. Never raises."""
    table = EFFORT_PARAM.get(provider) if isinstance(provider, str) else None
    if not table or not isinstance(value, str):
        return None
    for level in EFFORT_LEVELS:
        if table.get(level) == value:
            return level
    return None


def reasoning_headroom(level) -> int:
    """Extra max_tokens for hidden reasoning at an abstract level
    (REASONING_HEADROOM). 0 for an unknown level. Never raises."""
    return REASONING_HEADROOM.get(level, 0) if isinstance(level, str) else 0


# ---------------------------------------------------------------------------
# Keys (the only readers of key variables once PV-11 is done; guide rule 9)
# ---------------------------------------------------------------------------

def use_dev_keys(environ=None) -> bool:
    """True only when MINIME_USE_DEV_KEYS is exactly "1". CI, evals and local
    dev set it; production never does. `environ` (PV-13) is the mapping to
    read, for code that is handed one; the default is os.environ."""
    env = os.environ if environ is None else environ
    return str(env.get(USE_DEV_KEYS_ENV, "")).strip() == "1"


def api_key(key_env: str, environ=None):
    """The value of a key variable, or None when it is unset or blank.
    `environ` (PV-13): the mapping to read; the default is os.environ."""
    env = os.environ if environ is None else environ
    value = env.get(key_env)
    if value is None:
        return None
    value = str(value).strip()
    return value or None


def pool_keys(pool: str, environ=None) -> list:
    """NAMES (never values) of the configured keys of a pool, sorted by their
    number. Production: every variable `<key_prefix><digits>` with a non-blank
    value. With MINIME_USE_DEV_KEYS=1: only the pool's dev key, if it is set.
    `environ` (PV-13): the mapping to read, for code that is handed one (the
    code agent's `hello.build_chain(environ)`); the default is os.environ.
    KeyError on an unknown pool."""
    env = os.environ if environ is None else environ
    spec = POOLS[pool]
    if use_dev_keys(env):
        return [spec["dev_key_env"]] if api_key(spec["dev_key_env"], env) else []
    pattern = re.compile("^" + re.escape(spec["key_prefix"]) + "([0-9]+)$")
    found = []
    for name, value in env.items():
        match = pattern.match(name)
        if match and value.strip():
            found.append((int(match.group(1)), name))
    return [name for _, name in sorted(found)]


def primary_key(pool: str) -> str:
    """The name of the first configured key of a pool, or `<key_prefix>1`
    when none is set, so registries and tests always have a name to hold."""
    names = pool_keys(pool)
    return names[0] if names else POOLS[pool]["key_prefix"] + "1"


def pool_key_names(pool: str) -> list:
    """The account names the registry holds for a pool (PV-09): its configured
    keys (see `pool_keys`), or `[primary_key(pool)]` when none is set, so the
    registry is never empty (a fresh checkout, a test). Names only, never
    values. KeyError on an unknown pool."""
    return pool_keys(pool) or [primary_key(pool)]


def perplexity_key():
    """The Perplexity Search key, or None."""
    return api_key(PERPLEXITY_KEY_ENV)


# ---------------------------------------------------------------------------
# Chains
# ---------------------------------------------------------------------------

def slot_chain(slot: str, role=None) -> list:
    """The slot's preferred models followed by the tail, as chain steps:

        {"provider", "model", "pool", "key_env", "effort_class"}

    `provider`, `model` and `key_env` are the fields every existing chain step
    carries (see eo/dynamic_chain.chain_step_for); `pool` and `effort_class`
    are new. Per-call options (`max_tokens`, `timeout`, `json_mode`) stay with
    the caller. `key_env` is only a HINT: from PV-14 the balancer picks the
    key at call time. Returns fresh dicts each call. KeyError on an unknown
    slot."""
    cls = effort_class(slot, role)
    steps = []
    for key in SLOTS[slot] + tail_models(slot):
        model = MODELS[key]
        steps.append({
            "provider": model["provider"],
            "model": model["id"],
            "pool": model["pool"],
            "key_env": primary_key(model["pool"]),
            "effort_class": cls,
        })
    return steps


def step_key_hint(step):
    """The key variable NAME a chain step asks for, or None when it names none.

    A step's `key_env` is a hint (PD-11). PV-10 clears it on purpose in
    `eo.dynamic_chain.build_fallback_chain_excluding` ("any key of this pool
    but the ones my siblings use"). Until the balancer picks the key at call
    time (PV-14), whoever has to run such a step needs a concrete name: this
    returns the step's own `key_env` when it has one, otherwise `primary_key`
    of its pool (the step's `pool`, or the pool of its provider/model pair in
    the catalog). None for a step that names no catalog pool (a malformed
    step, a model the catalog does not know) and for a non-dict. Never raises.
    """
    if not isinstance(step, dict):
        return None
    hint = step.get("key_env")
    if isinstance(hint, str) and hint:
        return hint
    pool = step.get("pool")
    if not isinstance(pool, str) or pool not in POOLS:
        model_key = model_key_for(step.get("provider"), step.get("model"))
        pool = MODELS[model_key]["pool"] if model_key else None
    return primary_key(pool) if pool else None


def pool_order(slot: str) -> list:
    """Pool names in the order a slot prefers them: the pool of each of the
    slot's own models in turn, then the pools of the tail models, each pool
    once. `eo/worker_pool.py` uses it to put the keys of a role's preferred pool
    first (PV-09). KeyError on an unknown slot."""
    order = []
    for key in SLOTS[slot] + tail_models(slot):
        pool = MODELS[key]["pool"]
        if pool not in order:
            order.append(pool)
    return order


# ---------------------------------------------------------------------------
# Legacy names (guide Appendix B) -- so a resumed run, an old Panel plan or a
# stored `key_overrides` entry never raises KeyError after the registry shrinks
# ---------------------------------------------------------------------------

_LEGACY_GROQ = re.compile(
    r"^(GROQ_API_KEY(_[0-9]+)?|GROQ_RESERVE_[0-9]+|SGA_GROQ_[0-9]+|EO_INSPECTOR_GROQ_KEY_[0-9]+)$"
)
_LEGACY_GEMINI = re.compile(r"^GEMINI_API_KEY(_[0-9]+)?$")
_LEGACY_ANTHROPIC = re.compile(r"^ANTHROPIC_API_KEY$")
_LEGACY_OTHER = re.compile(
    r"^(MISTRAL_API_KEY(_[0-9]+)?"
    r"|OPENROUTER_API_KEY_[0-9]+|OPENROUTER_RESERVE_[0-9]+|EO_PANEL_OPENROUTER_KEY"
    r"|CLOUDFLARE_API_KEY_[0-9]+|CLOUDFLARE_ACCOUNT_ID_[0-9]+"
    r"|CF_SCANNER_RESERVE_[0-9]+_(API_TOKEN|ACCOUNT_ID)"
    r"|EO_PANEL_CLOUDFLARE_(API_TOKEN|ACCOUNT_ID)"
    r"|HUGGINGFACE_API_KEY(_[0-9]+)?)$"
)


def _is_pool_key_name(name, pool: str) -> bool:
    """True for a name that belongs to `pool` (production number or dev key)."""
    if not isinstance(name, str):
        return False
    spec = POOLS[pool]
    return name == spec["dev_key_env"] or bool(
        re.match("^" + re.escape(spec["key_prefix"]) + "[0-9]+$", name)
    )


def _is_new_key_name(name: str) -> bool:
    if name == PERPLEXITY_KEY_ENV:
        return True
    return any(_is_pool_key_name(name, pool) for pool in POOLS)


def _first_model(slot):
    models = SLOTS.get(slot) or SLOTS[DEFAULT_SLOT]
    return MODELS[models[0]]


def resolve_legacy_key_env(name: str, slot=None) -> str:
    """Turn any key variable name into the name of a configured key of the
    right pool (never an old name). Rules, from guide Appendix B:

      * a new name (`PROD_<POOL>_KEY_<n>`, `DEV_*`, `PERPLEXITY_API_KEY`) comes
        back unchanged;
      * an old Groq name -> `primary_key` of the Groq pool holding the first
        Groq model of the slot's order (`groq-20b` for `fast`, otherwise
        `groq-120b`; `groq-120b` with no slot);
      * an old Gemini / Anthropic name -> that provider's pool;
      * an old Mistral, OpenRouter, Cloudflare or HuggingFace name ->
        `primary_key` of the pool of the first model of the slot's order
        (`groq-120b` with no slot), with one warning;
      * anything else raises KeyError, so typos are not hidden.

    An unknown `slot` is treated like no slot."""
    if not isinstance(name, str):
        raise KeyError(name)
    if _is_new_key_name(name):
        return name
    if _LEGACY_GROQ.match(name):
        for key in SLOTS.get(slot) or SLOTS[DEFAULT_SLOT]:
            if MODELS[key]["provider"] == "groq":
                return primary_key(MODELS[key]["pool"])
        return primary_key("groq-120b")
    if _LEGACY_GEMINI.match(name):
        return primary_key("gemini")
    if _LEGACY_ANTHROPIC.match(name):
        return primary_key("anthropic")
    if _LEGACY_OTHER.match(name):
        pool = _first_model(slot)["pool"]
        _warn_once(("legacy-key", name, pool),
                   "model_catalog: retired key name %r mapped to pool %r", name, pool)
        return primary_key(pool)
    raise KeyError(name)


def _model_key_for(provider, model_id):
    """The MODELS key whose provider and exact id match, or None."""
    for key, model in MODELS.items():
        if model["provider"] == provider and model["id"] == model_id:
            return key
    return None


def resolve_legacy_step(step, slot=None) -> dict:
    """Make a stored chain step safe to run.

    * A step whose provider/model pair is NOT in the catalog (for example
      `qwen/qwen3.6-27b`, `mistral-medium-latest`,
      `@cf/meta/llama-3.3-70b-instruct-fp8-fast`, `openrouter/free`) is
      replaced by the primary step of `slot` (DEFAULT_SLOT when the slot is
      missing or unknown), with one warning. Per-call options of the stored
      step carry over where they still make sense: `timeout`; `json_mode`
      when the new model supports it; `max_tokens`, capped at the new model's
      `max_output_tokens`.
    * A step that IS in the catalog is returned as a copy, with a `key_env`
      that is not a key of its pool (an old name, or a key of another
      provider) replaced by `primary_key` of the model's pool. Valid hints
      are kept.

    Never raises on a malformed step."""
    slot_name = slot if slot in SLOTS else DEFAULT_SLOT
    stored = step if isinstance(step, dict) else {}
    model_key = _model_key_for(stored.get("provider"), stored.get("model"))

    if model_key is None:
        _warn_once(("step", stored.get("provider"), stored.get("model")),
                   "model_catalog: stored step %r/%r is not in the catalog; using the primary step of slot %r",
                   stored.get("provider"), stored.get("model"), slot_name)
        new = slot_chain(slot_name)[0]
        new_model = _model_key_for(new["provider"], new["model"])
        caps = MODELS[new_model]
        if "timeout" in stored:
            new["timeout"] = stored["timeout"]
        if stored.get("json_mode") and caps["supports_json_mode"]:
            new["json_mode"] = True
        max_tokens = stored.get("max_tokens")
        if isinstance(max_tokens, int) and not isinstance(max_tokens, bool) and max_tokens > 0:
            new["max_tokens"] = min(max_tokens, caps["max_output_tokens"])
        return new

    out = dict(stored)
    pool = MODELS[model_key]["pool"]
    out["pool"] = pool
    if not _is_pool_key_name(out.get("key_env"), pool):
        out["key_env"] = primary_key(pool)
    return out
