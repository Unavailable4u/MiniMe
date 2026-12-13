"""
agents/reviewer_fixer_lean.py — Combined Reviewer+Fixer, Part 2.4's tier-1
pipeline, third step. This is a genuinely new agent (the blueprint calls
it out as such) — tier 3's Reviewer Pool and Fixer Pool are two separate
multi-worker stages; a single small module doesn't need either the
redundancy (3 reviewers) or the partitioning (multiple fixer workers) that
exist for a multi-module tier-3 cycle.

One call does both jobs at once — review AND fix in the same pass —
since for one small module there's no independent value in reviewing
first and fixing second as two separate LLM calls; it's the same model
looking at the same code twice.

The models come from the catalog's chain for the role "reviewer_fixer_lean"
(eo/model_catalog.py ROLE_TO_SLOT).
"""
import json
import os
import sys

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from eo.errors import MissingDependencyError  # NEW — bug fix
from memory.bus import KEYS, read, write
from utils.llm_client import generate_text

SYSTEM_PROMPT = """You are reviewing and fixing ONE small, self-contained code \
module in a single pass. You will be given the module's spec and its code.
Find any bugs, missing edge-case handling, or spec mismatches, then fix them \
directly in the code. Keep the fix minimal and in the same style — do not \
restructure the module or introduce new files, adapters, or indirection \
layers unless the spec explicitly requires integrating with an external \
system (Part 8.5's simplicity constraint applies here too).

Respond with ONLY valid JSON, no markdown fences, no preamble, in exactly \
this shape:
{
  "issues_found": ["short description of each issue found, or empty list"],
  "code": "the full corrected code"
}
If no issues were found, return the original code unchanged in "code" and \
an empty "issues_found" list."""


def _strip_fences(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = text.split("```")[1]
        text = text.removeprefix("json")
    return text.strip()


def run(module: dict = None, session_id: str = None, path: str = None,
        domain: str = None) -> dict:
    if module:
        write(KEYS["tier1_code"], module)
    else:
        module = read(KEYS["tier1_code"])
        if not module:
            # Bug fix: consistent error type (see eo/errors.py). Same
            # "fixed pipeline, won't auto-heal" note as code_writer_lean.py.
            raise MissingDependencyError(
                "code_writer_lean",
                "No tier1_code found in memory and none passed in. "
                "Run code_writer_lean first.",
            )
    user_content = json.dumps(module)

    # Deferred import: eo.registry imports this module at load time and
    # eo.dynamic_chain imports eo.registry at its own module level.
    from eo.dynamic_chain import build_fallback_chain
    chain = build_fallback_chain("reviewer_fixer_lean")

    raw = generate_text(
        system_prompt=SYSTEM_PROMPT,
        user_content=user_content,
        chain=chain,
        agent_name="Reviewer+Fixer (lean)",
        session_id=session_id,
        path=path,  # Migration Part 27 §1: generate_text() now accepts `path` for real
        domain=domain,  # Migration Part 2 §2.6: cost-tracking gap
    )
    try:
        parsed = json.loads(_strip_fences(raw))
        fixed_code = parsed.get("code") or module.get("code", "")
        issues = parsed.get("issues_found", [])
    except json.JSONDecodeError:
        # Same discipline as fixer_pool.py: never propagate malformed
        # output downstream, fall back to the pre-fix version.
        fixed_code = module.get("code", "")
        issues = ["Reviewer+Fixer output was not valid JSON — kept original code."]
    result = {
        "name": module.get("name", "module"),
        "language": module.get("language", "python"),
        "code": fixed_code,
        "issues_found": issues,
    }
    write(KEYS["tier1_review_notes"], {"issues_found": issues})
    write(KEYS["tier1_fixed_code"], result)
    return result


if __name__ == "__main__":
    result = run()
    print(json.dumps(result, indent=2))