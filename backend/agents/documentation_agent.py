"""
agents/documentation_agent.py — Documentation Agent (Part 4, agent #14 of
the v5 Master Blueprint).

Its models come from the catalog: the chain of the role "documentation_agent"
(eo/model_catalog.py ROLE_TO_SLOT), called through generate_text() so the call
is usage-logged like every other agent's.

Runs after file_manager.py: docs describe what actually got written to
disk this cycle, not what was merely planned.

Unlike most agents, this one is allowed to touch the filesystem directly
(README.md only, never code) -- same trust level file_manager.py already
gives itself for README skeleton generation on cycle 1.
"""
import json
import os
import sys

from dotenv import load_dotenv

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from memory.bus import KEYS, read_many, write
from utils.llm_client import generate_text

load_dotenv()

APPS_ROOT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "apps")

SYSTEM_PROMPT = """You are a technical writer. You will be given a summary of
what was built/changed this cycle and the current file tree. Write updated
README content: what the app does, current features (done vs in progress),
how to run it, and a short "recent changes" note for this cycle.
Respond with ONLY valid JSON, no markdown fences, no preamble, in exactly
this shape:
{"readme_markdown": "# Full README content in markdown..."}
"""

def _strip_fences(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = text.split("```")[1]
        text = text.removeprefix("json")
    return text.strip()


def run(session_id: str = None, tier: int = None, domain: str = None) -> dict:
    # Batched into a single MGET instead of 4 sequential round trips --
    # these four keys are unrelated and none is used until after all of
    # them are read anyway.
    _vals = read_many(
        [KEYS["original_idea"], KEYS["feature_status"],
         KEYS["latest_report"], KEYS["file_map"]],
        default=None,
    )
    idea = _vals[KEYS["original_idea"]] or ""
    feature_status = _vals[KEYS["feature_status"]] or {}
    report = _vals[KEYS["latest_report"]] or {}
    file_map = _vals[KEYS["file_map"]] or {}
    # Migration Part B (session isolation fix): was read(KEYS["app_slug"], ...),
    # which -- "app_slug" being exempt from memory.bus's namespacing --
    # always reads the raw, UNSCOPED global Redis record, not this run's
    # own session-scoped slug (see api/task_runner.py's _run_tier3_hires()
    # and memory/bus.py's set_app_slug()). That let one session's docs
    # agent read (or silently fall back to None instead of) an entirely
    # unrelated session's app name.
    from memory.bus import get_current_app_slug
    slug = get_current_app_slug()

    user_prompt = json.dumps({
        "idea": idea,
        "feature_status": feature_status,
        "this_cycle_summary": report.get("summary", ""),
        "file_map": file_map,
    }, indent=2)

    # perf audit §4.4 / priority #7: was double-wrapped in call_with_retry
    # on top of generate_text()'s own chain-walk fallback — a real
    # multi-provider outage retried the whole CHAIN up to 4 times with
    # real sleeps (1/2/4/8s) in between, on top of generate_text() already
    # having walked every step in the chain once per attempt. generate_text()
    # is the single source of retry/fallback behavior now.
    #
    # Deferred import: eo.registry imports this module at load time and
    # eo.dynamic_chain imports eo.registry at its own module level.
    from eo.dynamic_chain import build_fallback_chain
    chain = build_fallback_chain("documentation_agent")

    raw_text = generate_text(SYSTEM_PROMPT, user_prompt, chain, agent_name="Documentation Agent",
                              session_id=session_id, tier=tier, domain=domain)
    doc = json.loads(_strip_fences(raw_text))
    write(KEYS["doc_output"], doc)

    if slug:
        readme_path = os.path.join(APPS_ROOT, slug, "README.md")
        if os.path.isdir(os.path.dirname(readme_path)):
            with open(readme_path, "w", encoding="utf-8") as f:
                f.write(doc.get("readme_markdown", ""))

    # Part 0 §0.1: this README is a node like anything else a domain
    # produces. workspace_id reuses the app slug for now (the coding
    # domain doesn't yet have a separate workspace concept the way
    # Notes/Research/Plan will) -- section="coding" distinguishes it from
    # nodes future domains write under their own section name.
    if slug:
        from eo.knowledge_graph import write_node
        write_node(
            workspace_id=slug,
            section="coding",
            node_type="note",
            title="README",
            content=doc.get("readme_markdown", ""),
            created_by="documentation_agent",
            session_id=session_id,
            tier=tier,
        )

    return doc


if __name__ == "__main__":
    print(json.dumps(run(), indent=2))