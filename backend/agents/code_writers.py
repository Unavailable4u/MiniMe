"""
agents/code_writers.py — Code Writer Pool (Part 4, agent #3 of the v5
Master Blueprint).

Modules are written genuinely in parallel via ThreadPoolExecutor, one worker
per selected account (5 workers, 8 in Expert and Beast). If there are more
modules than workers, accounts are reused round-robin.

Every worker takes the catalog's chain for the role "implementer"
(eo/model_catalog.py ROLE_TO_SLOT). Its account is a key hint (PD-11); a
caller's key_override also moves that key's model to the front.

Each call goes through utils.llm_client's generate_text(), so it is
usage-logged and fires usage_update events.
"""

import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from dotenv import load_dotenv

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from eo.output_guard import validate_module_code
from eo.worker_pool import _select_workers as _select_workers_for_role
from memory.bus import KEYS, read, write
from relay.emitter import emit_event
from utils.llm_client import generate_text

load_dotenv()

# Migration Part 9 §2: replaces the old static KEY_ENVS + RESERVE_KEY_ENVS
# lists (which kept reserve accounts idle outside Expert/Beast) with a
# registry-driven pool, ranked by live quota every run. Mode now only
# controls how many of the pool get used AT ONCE (see run()), not who's
# eligible to be picked -- base and reserve accounts are always both in
# the fairness rotation.
ROLE_TAG = "implementer"


def _select_workers(worker_count: int, key_override=None, session_id: str = None) -> list:
    """Thin wrapper over eo/worker_pool.py's shared, role_tag-parameterized
    selection (Part 6 §6.2 extraction). Byte-for-byte the same fairness
    rotation this module always had — _eligible_pool()/_select_workers()
    used to be defined here directly; they now live in eo/worker_pool.py
    so agents/content_adapter_pool.py can reuse the exact same logic
    instead of a copy-pasted second implementation. Kept as a local
    wrapper (rather than rewriting every call site below to import
    _select_workers_for_role directly) so this file's own run() doesn't
    need to change at all.

    session_id: NEW — CO4 patch 3, optional passthrough to the shared
    selector's own "worker_pool_selection" event — see that function's
    docstring. agent_name is fixed to ROLE_TAG here since that's the
    only role this wrapper ever selects for."""
    return _select_workers_for_role(ROLE_TAG, worker_count, key_override,
                                     session_id=session_id, agent_name=ROLE_TAG)


SYSTEM_PROMPT = """You are a focused implementer. Write complete, runnable Python code
for the module described below. Follow the spec exactly. Include basic input validation.
Do not invent features outside the spec. Output ONLY the code, no explanation, no markdown
code fences."""

# Part 8.5 simplicity constraint, verbatim from code_writer_lean.py (kept as
# a separate constant, duplicated rather than imported, so the two agents'
# prompts don't accidentally couple). Applied ONLY at tier 2 -- see
# _write_one_module(). Tier 3 (the full 5-worker roster) must NOT get this:
# per code_writer_lean.py's docstring, large multi-module tier-3 projects
# sometimes legitimately need adapter/service layers that a tier-2 directed
# refactor against a small existing app never does.
SIMPLICITY_CONSTRAINT = """

For small, self-contained modules, write the simplest correct \
implementation. Do not introduce adapter, bridge, or service-indirection \
layers unless the spec explicitly calls for integrating with an external \
system. A single file solving the stated problem is preferred over \
multiple files that only forward calls to each other."""


def _strip_fences(code: str) -> str:
    code = code.strip()
    if code.startswith("```"):
        code = code.split("```")[1]
        code = code.removeprefix("python")
        code = code.strip()
    return code


def _write_one_module(module_spec: dict, key_env: str, worker_id: int,
                       session_id: str = None, path: str = None,
                       domain: str = None, design_approach: str = None,
                       key_is_override: bool = False) -> tuple[str, str]:
    """
    Runs on one worker thread with one preferred account, via generate_text()
    (so usage gets logged). Returns (module_name, code).

    worker_id is this worker's key-slot number (1-5) for labeling only --
    it's not unique per module when there are more than 5 modules and keys
    get reused round-robin, which is intentional: it's the same worker/key
    doing a second module, not a 6th worker appearing.

    design_approach: Patch 8 (rollout guide §3) — logic_architect's own
    stage_output, if that role ran earlier in this plan (see run()'s own
    read of it below). Optional so every existing caller that hires
    "implementer" WITHOUT "logic_architect" ahead of it keeps working
    exactly as before with no design_approach field in the spec at all.
    """
    name = module_spec.get("name", "?")
    agent_name = f"code_writer_{worker_id}"
    emit_event("agent_start", session_id=session_id, agent=agent_name, path=path,
               payload={"label": f"Code Writer {worker_id} — {name}"})
    started = time.monotonic()

    def _done(code: str) -> tuple[str, str]:
        duration_ms = int((time.monotonic() - started) * 1000)
        summary = code if len(code) <= 300 else code[:300] + "..."
        emit_event("agent_done", session_id=session_id, agent=agent_name, path=path,
                   payload={"summary": summary, "duration_ms": duration_ms})
        return name, code

    from eo.dynamic_chain import build_fallback_chain_preferring  # deferred: it imports eo.registry
    chain = build_fallback_chain_preferring(ROLE_TAG, key_env, move_first=key_is_override)
    spec_for_prompt = dict(module_spec)
    if design_approach:
        # Patch 8 — folded into the SAME per-module JSON prompt payload
        # implementer already gets (not a separate message, not the whole
        # conversation-context prepend generic_worker roles get), so the
        # design decision actually reaches the code being written instead
        # of just sitting in the registry/execution-order metadata. Every
        # module in this spec's list gets the SAME design_approach text —
        # logic_architect designs at the task/plan level (see its own
        # ROLE_PROMPTS_SEED brief), not a separate approach per module.
        spec_for_prompt["design_approach"] = design_approach
    user_content = json.dumps(spec_for_prompt)

    # Tier 2 == a directed refactor against a small existing app (router.py's
    # DIRECTED_TASK_MAP), same spirit as tier-1/tier-0 -- gets the simplicity
    # constraint. Tier 3 == the full 19-agent loop building bigger, more
    # versatile projects -- keeps the bare prompt, unchanged from before.
    # Migration Part 26 fix: this used to check `tier == 2`, but callers
    # (eo/executor.py) now pass the string `path`, not the old int `tier`.
    # Per PATH_TO_TIER = {"instant": 0, "direct": 1, "fixed": 2, "adaptive": 3}
    # (eo/panel.py, eo/loop_v4.py), tier 2's path label is "fixed" -- so this
    # check is now on path, not a bare int comparison that would silently
    # never match again.
    system_prompt = SYSTEM_PROMPT
    if path == "fixed":
        system_prompt += SIMPLICITY_CONSTRAINT

    try:
        raw = generate_text(
            system_prompt,
            user_content,
            chain,
            agent_name=agent_name,
            session_id=session_id,
            path=path,  # Migration Part 27 §1: generate_text() now accepts `path` for real
            domain=domain,  # Migration Part 2 §2.6: cost-tracking gap
        )
        code = _strip_fences(raw)
        if not code:
            code = f"# CODE WRITER FAILED: model returned empty content. No code generated for module '{name}'."
    except RuntimeError as exc:
        code = f"# CODE WRITER FAILED: {exc}"

    return _done(code)


def _derive_specs_from_task_text(task_text: str, session_id: str = None,
                                  domain: str = None) -> dict:
    """Fallback spec synthesis for when this module gets hired directly by
    the tier-3 adaptive Panel WITHOUT the legacy "prompt_writer" role
    ahead of it in the plan. This module's original v5 contract assumed
    prompt_writer.run() had always already written KEYS["module_specs"]
    before this ran — a fine assumption for the old fixed 19-agent
    pipeline, not a safe one for the Panel's hires-driven pipeline (Part
    10), which is free to pick any subset of roles. Rather than crashing
    with a bare TypeError on `specs["modules"]` (the exact bug this fixes
    — a hired "implementer" with no "prompt_writer" upstream left
    module_specs unwritten -> None -> not subscriptable), ask the same
    kind of single-shot spec question prompt_writer.py asks, seeded
    directly from the raw task text, and write the result to the same key
    so any later reader still finds it there.
    """
    from utils.llm_client import generate_text
    spec_prompt = """You are a technical spec writer. Given a task description, break it
into 1-3 independent modules that can be built in parallel without depending on each
other's internal code (only on their defined interface). If the task is small enough
to be one module, return just one.

Output ONLY a JSON object with a "modules" key containing a list. Each module must have:
- "name": short module name
- "description": what it does
- "inputs": expected inputs
- "outputs": expected outputs
- "edge_cases": list of edge cases to handle

Respond with ONLY valid JSON, no markdown, no explanation."""
    from eo.dynamic_chain import build_fallback_chain  # deferred: it imports eo.registry
    chain = build_fallback_chain(ROLE_TAG)
    try:
        raw_text = generate_text(
            spec_prompt, f"Task: {task_text}", chain,
            agent_name="Code Writers (spec fallback)", session_id=session_id,
            domain=domain,  # Migration Part 2 §2.6: cost-tracking gap
        ).strip()
        if raw_text.startswith("```"):
            raw_text = raw_text.split("```")[1]
            raw_text = raw_text.removeprefix("json")
            raw_text = raw_text.strip()
        specs = json.loads(raw_text)
        if not specs.get("modules"):
            raise ValueError("empty modules list")
    except Exception:
        # Last-resort single module so this never hard-crashes even if
        # the fallback LLM call itself fails -- one module named after
        # the task is always a valid, if unrefined, plan.
        specs = {"modules": [{
            "name": "main",
            "description": task_text or "Implement the requested task.",
            "inputs": "see description",
            "outputs": "see description",
            "edge_cases": [],
        }]}
    write(KEYS["module_specs"], specs)
    return specs


def run(session_id: str = None, path: str = None, expanded: bool = False,
        key_override=None, task_text: str = None, domain: str = None):
    """
    Migration Part 5 §2.3 — key_override, if given, is the Panel's specific
    account-selection decision for this hire (eo.router's
    build_execution_graph_from_hires(), threaded through by
    eo.executor.execute_graph()):

    key_override: None (default) -> workers from the registry's pool
        (_select_workers()).
    key_override: a single key_env string -> every module prefers that account.
    key_override: a list of key_env strings -> use exactly those accounts
        as the parallel worker pool for this call, instead of
        the registry's pool -- this is what a multi-hire "implementer"
        staffing decision (build_execution_graph_from_hires()'s
        list-handling) turns into.

    task_text: NEW — bug fix. Only used as a fallback seed for
    _derive_specs_from_task_text() when KEYS["module_specs"] hasn't been
    written yet (see that function's docstring). Optional so every
    existing caller that doesn't pass it keeps working exactly as before
    whenever prompt_writer DID already run.
    """
    specs = read(KEYS["module_specs"])
    if not specs or not specs.get("modules"):
        specs = _derive_specs_from_task_text(task_text, session_id=session_id, domain=domain)
    modules = specs["modules"]
    results = {}

    # Patch 8 (rollout guide §3) — logic_architect is a tag-driven
    # generic_worker role (eo/registry.py's AGENT_CAPABILITIES), so its
    # output lands at stage_output:{session_id}:logic_architect
    # (agents/generic_worker.py's own convention), NOT one of the legacy
    # v5 bus keys this module's other reads use. None (default) if
    # logic_architect wasn't hired ahead of "implementer" in this plan,
    # or session_id itself is unset (e.g. the __main__ block below) —
    # either way _write_one_module() below treats a missing
    # design_approach exactly like today's behavior, unchanged.
    design_approach = read(f"stage_output:{session_id}:logic_architect", default=None) if session_id else None

    worker_count = 8 if expanded else 5
    key_envs = _select_workers(worker_count, key_override, session_id=session_id)

    with ThreadPoolExecutor(max_workers=len(key_envs)) as executor:
        futures = {
            executor.submit(
                _write_one_module, module, key_envs[i % len(key_envs)],
                (i % len(key_envs)) + 1, session_id=session_id, path=path,
                domain=domain, design_approach=design_approach,
                key_is_override=bool(key_override),
            ): module
            for i, module in enumerate(modules)
        }
        for future in as_completed(futures):
            name, code = future.result()
            # D3 Part 2: guard the module code before it's trusted downstream
            # by sandbox_tester.py. Fail-open, matching _write_one_module()'s
            # own pattern above -- a validation failure marks this module
            # failed rather than crashing the whole run.
            is_valid, reason = validate_module_code(code)
            if not is_valid:
                print(f"    [Code Writer] module '{name}' failed output validation ({reason}); marking as failed")
                code = f"# CODE WRITER FAILED: output validation failed ({reason})"
            results[name] = code
            print(f"    [Code Writer] wrote module: {name} ({len(code)} chars)")

    write(KEYS["submitted_code"], results)
    return results


if __name__ == "__main__":
    results = run()
    for name, code in results.items():
        print(f"\n=== {name} ===")
        print(code[:300] + ("..." if len(code) > 300 else ""))