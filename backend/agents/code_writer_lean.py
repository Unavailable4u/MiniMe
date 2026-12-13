"""
agents/code_writer_lean.py — Code Writer for the tier-1 "lean" pipeline.

Single-module counterpart of agents/code_writers.py: it reads one module spec,
makes one model call and writes the result to KEYS["tier1_code"]. The models
come from the catalog's chain for the role "code_writer_lean"
(eo/model_catalog.py ROLE_TO_SLOT), through generate_text() so the call is
usage-logged.
"""
import json
import os
import sys

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from eo.errors import MissingDependencyError  # NEW — bug fix
from memory.bus import KEYS, read, write
from utils.llm_client import generate_text

# Part 8.5's simplicity constraint, verbatim from the blueprint text.
SYSTEM_PROMPT = """You are a code generator for a lean, single-file build task. \
Given a JSON module spec (name, description, language, inputs, outputs, \
edge_cases, constraints), write the complete, working code for that module \
in the language specified by the spec's "language" field. If "language" is \
missing or empty, default to Python.

Honor every item in "constraints" as an explicit user requirement (e.g. \
brevity, no external libraries, a specific technique) alongside the \
functional spec.

For small, self-contained modules, write the simplest correct \
implementation. Do not introduce adapter, bridge, or service-indirection \
layers unless the spec explicitly calls for integrating with an external \
system. A single file solving the stated problem is preferred over \
multiple files that only forward calls to each other.

Respond with ONLY the raw code, no markdown code fences, no explanation, \
no commentary before or after."""


def _strip_fences(code: str) -> str:
    code = code.strip()
    if code.startswith("```"):
        code = code.split("```")[1]
        # first line after the opening fence is often a language tag
        # (python, c, cpp, javascript, ...) regardless of what language
        # was actually requested — drop it if it looks like a bare tag
        # rather than actual code.
        lines = code.split("\n", 1)
        if len(lines) > 1 and lines[0].strip().isalpha():
            code = lines[1]
        code = code.strip()
    return code


def run(module_spec: dict = None, session_id: str = None, path: str = None,
        domain: str = None) -> dict:
    if module_spec:
        write(KEYS["tier1_module_spec"], module_spec)
    else:
        module_spec = read(KEYS["tier1_module_spec"])
        if not module_spec:
            # Bug fix: consistent error type (see eo/errors.py). This is
            # the tier-1 "lean" fixed pipeline (path="direct") -- won't
            # auto-heal via executor.py's adaptive-only insertion, same
            # note as sandbox_tester_lean's identical fix.
            raise MissingDependencyError(
                "prompt_writer_lean",
                "No tier1_module_spec found in memory and none passed in. "
                "Run prompt_writer_lean first.",
            )
    name = module_spec.get("name", "module")
    user_content = json.dumps(module_spec)

    # Deferred import: eo.registry imports this module at load time and
    # eo.dynamic_chain imports eo.registry at its own module level.
    from eo.dynamic_chain import build_fallback_chain
    chain = build_fallback_chain("code_writer_lean")

    try:
        raw = generate_text(
            SYSTEM_PROMPT,
            user_content,
            chain,
            agent_name="Code Writer (lean)",
            session_id=session_id,
            path=path,  # Migration Part 27 §1: generate_text() now accepts `path` for real
            domain=domain,  # Migration Part 2 §2.6: cost-tracking gap
        )
        code = _strip_fences(raw)
        if not code:
            code = f"# CODE WRITER FAILED: model returned empty output for '{name}'."
    except RuntimeError as exc:
        code = f"# CODE WRITER FAILED: {exc}"

    result = {"name": name, "language": module_spec.get("language") or "python", "code": code}
    write(KEYS["tier1_code"], result)
    return result


if __name__ == "__main__":
    spec = read(KEYS["tier1_module_spec"], default={"name": "reverse_string", "description": "reverse a string from stdin"})
    result = run(spec)
    print(result["code"])