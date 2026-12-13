"""
agents/security_scanner.py — Security/Dependency Scanner Pool (Part 4,
agent #12 of the v5 Master Blueprint).

5 parallel workers (8 in Expert and Beast), one per module (round-robin if
there are more modules than workers). Each takes the catalog's chain for the
role "security_reviewer" (eo/model_catalog.py ROLE_TO_SLOT); a worker's account
is a key hint, and a caller's key_override also moves that key's model to the
front.

Runs after structure_architect.py, before file_manager.py: scan the final
code right before it's written to disk, not before Fixer Pool has had a
chance to patch anything (scanning pre-fix code would just re-flag issues
the Fixer already resolved).

Output, written to KEYS["security_scan_results"]:
{
  "module_name": {"findings": [{"severity": "...", "description": "..."}]}
}
"""
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from dotenv import load_dotenv

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agents.static_scan import run_static_scan
from eo.quota_sentinel import get_quota_snapshot
# AGENT_CAPABILITIES deliberately NOT imported here at the top of the
# file -- see the matching import at the BOTTOM of this file for why.
from memory.bus import KEYS, read, write
from relay.emitter import emit_event
from utils.llm_client import generate_text

load_dotenv()

# The registry tag that makes an account eligible, and the catalog role.
ROLE_TAG = "security_reviewer"


def _eligible_pool() -> list:
    return [key for key, info in AGENT_CAPABILITIES.items() if ROLE_TAG in info.get("natural_roles", [])]


def _select_workers(worker_count: int, key_override=None) -> list:
    """Panel-driven hires (key_override, a key name or a list of them) win
    outright. Otherwise ranks the full eligible pool by today's live usage
    and takes the `worker_count` least-used accounts."""
    if key_override:
        return key_override if isinstance(key_override, list) else [key_override]
    pool = _eligible_pool()
    if not pool:
        raise RuntimeError("security_scanner: no accounts tagged 'security_reviewer' in AGENT_CAPABILITIES.")
    snapshot = get_quota_snapshot()
    ranked = sorted(pool, key=lambda k: (snapshot.get(k) or {}).get("pct") or 0.0)
    # PV-09: exactly `worker_count` entries, cycling when there are fewer accounts than workers
    # (the registry is now a view of the catalog, a handful of keys); the keys are hints (PD-11).
    return [ranked[i % len(ranked)] for i in range(max(0, worker_count))]


SYSTEM_PROMPT = """You are a security auditor. You will be given one code
module PLUS the raw findings already reported by two real, deterministic
static-analysis tools (Gitleaks for hardcoded secrets, Semgrep for broader
issues: injection risks, unsafe deserialization, missing input validation,
unsafe dependency usage, path traversal, and similar). The tools already
found these issues by actually scanning the code -- your job is NOT to
re-scan it yourself or invent additional findings beyond what they
reported. Your job is to turn each raw tool finding into a clear,
specific, developer-readable description: explain the actual risk and
where it is, using the surrounding code for context. Never drop a tool
finding just because you suspect it's a false positive -- say so within
that finding's own description instead, don't silently omit it. If the
tool findings list you're given is empty, return an empty findings list.
Respond with ONLY valid JSON, no markdown fences, no preamble, in exactly
this shape:
{
  "findings": [{"severity": "critical|moderate|minor", "description": "..."}]
}
"""


def _strip_fences(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = text.split("```")[1]
        text = text.removeprefix("json")
    return text.strip()


def _scan_one(module_name: str, code: str, key_env: str, session_id: str = None, path: str = None,
               domain: str = None, key_is_override: bool = False) -> tuple:
    """
    Stage 6 step 5: fires agent_start/agent_done labeled scanner_{key_env}.
    Accounts are reused round-robin when there are more modules than workers,
    same as code_writers.py.

    The answer is JSON by instruction only (SYSTEM_PROMPT); the broad except
    below covers a reply that is not.
    """
    label = key_env
    agent_name = f"scanner_{label}"
    emit_event("agent_start", session_id=session_id, agent=agent_name, path=path,
               payload={"label": f"Scanner {label} — {module_name}"})
    started = time.monotonic()

    # B2: real tools first (Gitleaks + Semgrep, deterministic, run inside an
    # E2B sandbox -- see agents/static_scan.py). The LLM call below only
    # fires if there's something to summarize; a module the tools found
    # clean skips the LLM call entirely, same "gate it, don't run it
    # unconditionally" reasoning CO1's output_organizer uses.
    tool_result = run_static_scan(module_name, code)
    tool_findings = tool_result["findings"]
    tool_error = tool_result["tool_error"]

    if not tool_findings:
        result = {"findings": [], "error": None, "tool_error": tool_error}
        duration_ms = int((time.monotonic() - started) * 1000)
        summary = "no findings" if not tool_error else f"scan tools failed: {tool_error}"
        emit_event("agent_done", session_id=session_id, agent=agent_name, path=path,
                   payload={"summary": summary, "duration_ms": duration_ms})
        return module_name, result

    from eo.dynamic_chain import build_fallback_chain_preferring  # deferred: it imports eo.registry
    chain = build_fallback_chain_preferring(ROLE_TAG, key_env, move_first=key_is_override)

    try:
        raw_text = generate_text(
            SYSTEM_PROMPT,
            json.dumps({"module": module_name, "code": code[:6000], "tool_findings": tool_findings}),
            chain,
            agent_name=agent_name,
            session_id=session_id,
            path=path,  # Migration Part 27 §1: generate_text() now accepts `path` for real
            domain=domain,  # Migration Part 2 §2.6: cost-tracking gap
        )
        result = json.loads(_strip_fences(raw_text))
        # The LLM summarizes, it doesn't invent from a blank page -- if it
        # returns nothing usable, fall back to the tools' own raw findings
        # rather than silently losing real, tool-confirmed issues.
        if not result.get("findings"):
            result["findings"] = tool_findings
    except Exception as exc:
        # LLM summarization failed -- the tool findings themselves are
        # still real and still worth surfacing, so don't drop them.
        result = {"findings": tool_findings, "error": str(exc)}

    result["tool_error"] = tool_error
    duration_ms = int((time.monotonic() - started) * 1000)
    findings = result.get("findings", [])
    if result.get("error"):
        summary = f"scan failed: {result['error']}"
    elif findings:
        summary = f"{len(findings)} finding(s)"
    else:
        summary = "no findings"
    emit_event("agent_done", session_id=session_id, agent=agent_name, path=path,
               payload={"summary": summary, "duration_ms": duration_ms})
    return module_name, result


def run(session_id: str = None, path: str = None, expanded: bool = False,
        key_override=None, domain: str = None) -> dict:
    """
    key_override: None (default) -> workers from the registry's pool.
    key_override: a single key_env string -> every module prefers that account.
    key_override: a list of key_env strings -> those accounts are the pool.
    """
    submitted_code = read(KEYS["fixed_code"], default=None) or read(KEYS["submitted_code"], default={})
    if not submitted_code:
        write(KEYS["security_scan_results"], {})
        return {}

    modules = list(submitted_code.items())
    worker_count = 8 if expanded else 5
    key_envs = _select_workers(worker_count, key_override)
    results = {}
    with ThreadPoolExecutor(max_workers=len(key_envs)) as executor:
        futures = {}
        for i, (name, data) in enumerate(modules):
            code = data.get("code", "") if isinstance(data, dict) else str(data)
            key_env = key_envs[i % len(key_envs)]
            futures[executor.submit(_scan_one, name, code, key_env, session_id=session_id, path=path,
                                     domain=domain, key_is_override=bool(key_override))] = name
        for future in as_completed(futures):
            name, result = future.result()
            results[name] = result

    write(KEYS["security_scan_results"], results)
    return results


# Deliberately imported here, at the bottom of the file, not at the top:
# eo.registry.py's own bottom-of-file import block registers this module
# in REGISTRY via `security_scanner.run`, which requires run() to already
# be defined. If this module is the first one actually imported in a
# given process -- rather than eo.registry -- a top-level import here
# would mean Python is still sitting on this line when eo.registry
# reaches that reference, and run wouldn't exist yet: AttributeError:
# partially initialized module 'agents.security_scanner' has no
# attribute 'run'. Placing the import down here, after every name this
# module defines, guarantees eo.registry always sees a fully-formed
# module, regardless of which of the two a given process happens to
# import first. Same reasoning as the matching bottom-of-file import in
# agents/generic_worker.py.
from eo.registry import AGENT_CAPABILITIES  # noqa: E402

if __name__ == "__main__":
    print(json.dumps(run(), indent=2))