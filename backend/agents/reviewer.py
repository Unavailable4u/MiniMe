"""
agents/reviewer.py — Reviewer Pool

- 3 genuinely parallel workers (5 in Expert and Beast). Voter i takes the
  catalog's chain of slot vote-a, vote-b or vote-c (i mod 3), so the first
  choices are gpt-oss-120b, Haiku and Gemini in turn and every chain still ends
  with every other model (PV-12; eo/dynamic_chain.py build_voter_chain).
  A worker's account is a key hint; a caller's key_override also moves that
  key's model to the front.
- The independent review outputs are merged by review_aggregator.py
  (deterministic, no LLM) into the single review_notes object that
  fixer_tester.py already expects.

Migration Part 11 §2: each worker's prompt also gets NEXT_TAG_INSTRUCTION
appended (agents/generic_worker.py's shared tag mechanism), so a reviewer
can flag that its own findings need another pass from a specific earlier
or later stage, not just list issues. Each worker's raw output has its
NEXT: tag parsed off (via agents.generic_worker.parse_next_tag) BEFORE
JSON parsing -- the tag line is never part of the JSON body. run_reviewer()
merges the 3 (or 5, expanded) workers' votes deterministically: majority
vote wins; on a tie or no majority, the first non-DONE vote by worker
order wins; if every worker said DONE (or gave no parseable tag),
next_destination is None. The merged value is written straight into
review_notes -- safe, since that dict previously only ever had
"issues"/"summary".
"""

import json
import os
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed

from dotenv import load_dotenv

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# NEXT_TAG_INSTRUCTION/parse_next_tag deliberately NOT imported at module
# level here (deferred into _run_one_worker() below instead). eo.registry
# imports this module (reviewer) at load time to register it in REGISTRY,
# and agents.generic_worker imports eo.registry at ITS OWN top level --
# a top-level import here would close the loop:
#   agents.generic_worker -> eo.registry -> agents.reviewer -> agents.generic_worker
# and fail with "cannot import name 'NEXT_TAG_INSTRUCTION' from partially
# initialized module" the moment generic_worker is imported first. Every
# other agents/*.py module that needs a name from generic_worker already
# defers the import the same way -- see e.g. agents/fixer_pool.py,
# agents/mind_mapper.py, agents/source_manager.py.
from agents.review_aggregator import aggregate_reviews
from eo.worker_pool import _select_workers as _select_workers_for_role
# AGENT_CAPABILITIES deliberately NOT imported here at the top of the
# file -- see the matching import at the BOTTOM of this file for why.
from memory.bus import KEYS, read, write
from relay.emitter import emit_event
from utils.llm_client import generate_text

load_dotenv()

# Migration Part 9 §2.1: replaces the old static GROQ_KEY_ENVS +
# GROQ_RESERVE_KEY_ENVS lists with a registry-driven pool, ranked by live
# quota every run — same pattern as code_writers.py, see that module's
# _eligible_pool()/_select_workers() docstrings for the full reasoning.
ROLE_TAG = "verifier"


def _select_workers(worker_count: int, key_override=None) -> list:
    """Thin wrapper over eo/worker_pool.py's shared selection (PV-12, the
    private picker is gone): exactly `worker_count` key hints, or the Panel's
    key_override outright. The keys are only hints (PD-11); each voter's MODEL
    comes from its vote slot (see _run_one_worker)."""
    return _select_workers_for_role(ROLE_TAG, worker_count, key_override, agent_name=ROLE_TAG)


SYSTEM_PROMPT = """You are a strict code reviewer. You will be given JSON containing
multiple code modules submitted by different writers. List every bug, security risk,
and interface mismatch between modules. Rate each issue: critical, moderate, minor.
Be specific about which module/file the issue is in.

Respond with ONLY valid JSON, no markdown fences, no preamble, in exactly this shape:
{
  "issues": [
    {"module": "module_name", "severity": "critical|moderate|minor", "description": "..."}
  ],
  "summary": "one or two sentence overall verdict"
}
If there are no issues, return an empty issues list.
"""


def _strip_fences(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = text.split("```")[1]
        text = text.removeprefix("json")
    return text.strip()


def _run_one_worker(worker_index: int, key_env: str, user_prompt: str,
                     session_id: str = None, path: str = None,
                     domain: str = None, key_is_override: bool = False) -> tuple:
    """
    Runs on one thread. Returns (review_dict, next_destination) --
    review_dict is a parsed review dict, or an empty review (not a crash)
    if both fail -- one bad worker shouldn't sink the whole pool's
    aggregation. next_destination is this worker's own NEXT: vote, or
    None if both fail, the output wasn't valid JSON, or the worker simply
    voted DONE / gave no tag at all.

    Stage 6 step 5: fires agent_start/agent_done per worker so the
    frontend's live activity panel shows all 3 reviewers running at
    once. Unlike Code Writer Pool's workers, each reviewer_N here is
    reviewing the SAME submitted_code, not a different module -- expect
    to see similar/overlapping content across the 3 lanes, with
    potentially different verdicts. That's the reviewer-pool pattern
    (independent opinions -> aggregated), not a bug.
    """
    from agents.generic_worker import NEXT_TAG_INSTRUCTION, parse_next_tag  # deferred -- see top-of-file note

    agent_name = f"reviewer_{worker_index}"
    emit_event("agent_start", session_id=session_id, agent=agent_name, path=path,
               payload={"label": f"Reviewer {worker_index}"})
    started = time.monotonic()

    # PV-12: voter i starts on the model family of slot vote-a/b/c (i mod 3), so a
    # committee of two or more is never one model; the chain still ends with every
    # other catalog model. A caller's key_override moves its model first instead.
    from eo.dynamic_chain import build_voter_chain  # deferred: it imports eo.registry
    chain = build_voter_chain(ROLE_TAG, worker_index - 1, key_env, move_first=key_is_override)

    try:
        raw = generate_text(SYSTEM_PROMPT + NEXT_TAG_INSTRUCTION, user_prompt, chain,
                             agent_name=agent_name, session_id=session_id, path=path,
                             domain=domain)  # Migration Part 2 §2.6: cost-tracking gap
    except RuntimeError as exc:
        print(f"  [Reviewer {worker_index}] {exc}")
        result = {"issues": [], "summary": f"Reviewer {worker_index} produced no output (every model failed)."}
        duration_ms = int((time.monotonic() - started) * 1000)
        emit_event("agent_done", session_id=session_id, agent=agent_name, path=path,
                   payload={"summary": result["summary"], "duration_ms": duration_ms})
        return result, None

    # Migration Part 11 §2: the NEXT: tag is parsed off BEFORE JSON
    # parsing -- it lives on its own final line, outside the JSON body
    # the reviewer was asked to produce, so it must come off first or
    # json.loads() would choke on the trailing text.
    body, next_destination = parse_next_tag(raw)
    cleaned = _strip_fences(body)
    try:
        result = json.loads(cleaned)
    except json.JSONDecodeError:
        result = {"issues": [], "summary": f"Reviewer {worker_index} output was not valid JSON, discarded."}
        next_destination = None

    duration_ms = int((time.monotonic() - started) * 1000)
    summary = result.get("summary", "") or f"{len(result.get('issues', []))} issue(s) found"
    emit_event("agent_done", session_id=session_id, agent=agent_name, path=path,
               payload={"summary": summary, "duration_ms": duration_ms})
    return result, next_destination


def _merge_next_destinations(votes: list) -> str:
    """
    Migration Part 11 §2: deterministic merge of the reviewer pool's
    per-worker NEXT: votes -- majority wins; on a tie or no majority, the
    first non-None vote by worker order wins; if every worker said DONE
    (None), the merged result is None.
    """
    cast = [v for v in votes if v]
    if not cast:
        return None
    counts = Counter(cast)
    top_count = max(counts.values())
    winners = [v for v in cast if counts[v] == top_count]
    # `cast` is already in worker order, so the first element of `winners`
    # in that order is both "the majority winner" (if top_count > 1 and
    # unique) and "the first non-DONE vote by worker order" (the
    # tie/no-majority fallback) -- one pass covers both rules.
    for v in cast:
        if v in winners:
            return v
    return None


def run_reviewer(session_id: str = None, path: str = None, expanded: bool = False,
                  key_override=None, domain: str = None):
    """
    Migration Part 5 §2.3 — key_override, if given, is the Panel's specific
    account-selection decision for this hire (mirrors code_writers.py's
    run(), see that module's docstring for the full three-case explanation):

    key_override: None (default) -> workers from the registry's pool.
    key_override: a single key_env string -> every review worker prefers that
        account.
    key_override: a list of key_env strings -> those accounts are the pool.
    """
    submitted_code = read(KEYS["submitted_code"])
    if not submitted_code:
        # Migration Part 26 fix: a hires-driven plan can staff a
        # "verifier" role (which resolves to this module, per
        # eo/registry.py's REAL_ACTION_ROLES) without ever having staffed
        # an "implementer" first -- e.g. a hardware/embedded task hiring
        # only custom roles like "hardware_expert"/"embedded_software_developer"
        # through generic_worker. In that case nothing ever wrote
        # submitted_code, through no fault of this call. Raising here used
        # to crash the whole run; failing soft instead lets the plan
        # continue past a review step that genuinely has nothing to
        # review. Shape matches aggregate_reviews()'s normal return
        # ("issues"/"summary") plus next_destination, so callers that read
        # either key (e.g. eo/loop_controller.py's _extract_critical_issue)
        # keep working unchanged.
        review_notes = {
            "issues": [],
            "summary": "Reviewer skipped: no submitted_code found in memory "
                       "(no Code Writer step ran before this one).",
            "next_destination": None,
        }
        write(KEYS["review_notes"], review_notes)
        return review_notes

    user_prompt = (
        "Here is the submitted code from all modules this cycle:\n\n"
        + json.dumps(submitted_code, indent=2)
    )

    worker_count = 5 if expanded else 3
    key_envs = _select_workers(worker_count, key_override)

    member_reviews = [None] * len(key_envs)
    next_votes = [None] * len(key_envs)
    with ThreadPoolExecutor(max_workers=len(key_envs)) as executor:
        futures = {
            executor.submit(_run_one_worker, i + 1, key_env, user_prompt,
                             session_id=session_id, path=path, domain=domain,
                             key_is_override=bool(key_override)): i
            for i, key_env in enumerate(key_envs)
        }
        for future in as_completed(futures):
            i = futures[future]
            member_reviews[i], next_votes[i] = future.result()

    review_notes = aggregate_reviews(member_reviews)
    # Migration Part 11 §2: safe to add directly -- review_notes only
    # ever had "issues"/"summary" before this.
    review_notes["next_destination"] = _merge_next_destinations(next_votes)
    write(KEYS["review_notes"], review_notes)
    return review_notes


# Deliberately imported here, at the bottom of the file, not at the top:
# eo.registry.py's own bottom-of-file import block registers this module
# in REGISTRY via `reviewer.run_reviewer`, which requires run_reviewer()
# to already be defined. If this module (agents.reviewer) is the first
# one actually imported in a given process -- rather than eo.registry --
# a top-level import here would mean Python is still sitting on this line
# when eo.registry reaches that reference, and run_reviewer wouldn't
# exist yet: AttributeError: partially initialized module
# 'agents.reviewer' has no attribute 'run_reviewer'. Placing the import
# down here, after every name this module defines, guarantees eo.registry
# always sees a fully-formed module, regardless of which of the two a
# given process happens to import first. Same reasoning as the matching
# bottom-of-file import in agents/generic_worker.py.
from eo.registry import AGENT_CAPABILITIES  # noqa: E402,F401

if __name__ == "__main__":
    notes = run_reviewer()
    print(json.dumps(notes, indent=2))