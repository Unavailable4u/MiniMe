import json
import os
import sys

from dotenv import load_dotenv

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from eo.errors import MissingDependencyError  # NEW — bug fix
from memory.bus import KEYS, read, read_many, write
from utils.llm_client import generate_text

load_dotenv()

# PV-11b: this module no longer carries a static last-resort chain. The chain is
# the catalog's chain for the role "report_writer" (eo/model_catalog.py), built
# inside run_report_writer(); it is never empty.

SYSTEM_PROMPT = """You are a report writer for an autonomous coding pipeline.
Summarize this cycle in under 200 words for the next planner. Cover: what got
built, what's still broken, what should be prioritized next cycle. Be honest
about failures. Write in plain language, not JSON -- this is read by a human
and by the next planning agent as plain text.
"""


def run_report_writer(session_id: str = None, domain: str = None):
    # Batched into a single MGET instead of 5 sequential round trips --
    # these five keys are unrelated and none is used until after all of
    # them are read anyway.
    _vals = read_many(
        [KEYS["fixed_code"], KEYS["submitted_code"], KEYS["test_results"],
         KEYS["review_notes"], KEYS["current_plan"]],
        default=None,
    )
    fixed_code = _vals[KEYS["fixed_code"]]
    submitted_code = _vals[KEYS["submitted_code"]]
    # Bug fix: fall back to submitted_code, same reasoning as
    # sandbox_tester.py's own fallback -- report_writer can still write a
    # meaningful cycle summary from the Code Writers' raw output even if
    # the Fixer Pool never ran (e.g. review found nothing to fix).
    code_source = fixed_code or submitted_code
    test_results = _vals[KEYS["test_results"]]
    review_notes = _vals[KEYS["review_notes"]]
    current_plan = _vals[KEYS["current_plan"]] or {}
    if not code_source:
        # Bug fix: was `raise ValueError(...)`. "implementer" specifically
        # (not "fixer") -- if code_source is empty, code_writers.py never
        # ran at all, so that's the actual missing step; fixer_pool.py has
        # its own fallback (see agents/sandbox_tester.py) for "ran but
        # nothing needed fixing."
        raise MissingDependencyError(
            "implementer", "Missing fixed_code/submitted_code in memory. Run the Code Writers first."
        )
    if not test_results:
        # NOT converted to MissingDependencyError: the sandbox-testing step
        # isn't a role the Panel can hire on its own (it isn't in
        # eo/registry.py's REAL_ACTION_ROLES -- it's wired into the fixed
        # tier-1/tier-2 pipelines directly), so there's no role name to
        # meaningfully hand executor.py here. Still write a best-effort
        # report rather than hard-failing the whole task over a summary
        # step -- untested code is worth reporting on too.
        test_results = {}
        print("  [Report Writer] no test_results in memory — writing the report without them.")

    user_prompt = (
        "Review notes from this cycle:\n" + json.dumps(review_notes, indent=2)
        + "\n\nFixed code modules (names only, not full code, to keep this short):\n"
        + json.dumps(list(code_source.keys()))
        + "\n\nSandbox test results:\n" + json.dumps(test_results, indent=2)
    )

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
    chain = build_fallback_chain("report_writer")

    report_text = generate_text(SYSTEM_PROMPT, user_prompt, chain, agent_name="Report Writer",
                                 session_id=session_id, domain=domain)

    failed_modules = [
        name for name, result in test_results.items()
        if not result.get("passed", False)
    ]
    all_passed = len(failed_modules) == 0

    target_feature = current_plan.get("target_feature")
    if target_feature:
        feature_status = read(KEYS["feature_status"], default={})
        feature_status[target_feature] = "done" if all_passed else "in_progress"
        write(KEYS["feature_status"], feature_status)

    report_record = {
        "text": report_text,
        # Migration Part 26 fix (§2): documentation_agent.py and
        # memory_search.py both read report.get("summary", "") -- there
        # was never a "summary" key, only "text", so every generated
        # README's "recent changes" section and every cross-cycle memory
        # embedding silently got an empty string instead of the actual
        # cycle summary. Adding "summary" as an alias here (rather than
        # renaming "text" outright) fixes both readers immediately
        # without risking any other consumer that might already depend
        # on the "text" key.
        "summary": report_text,
        "all_tests_passed": all_passed,
        "failed_modules": failed_modules,
        "target_feature": target_feature,
    }
    write(KEYS["latest_report"], report_record)
    return report_record


if __name__ == "__main__":
    report = run_report_writer()
    print(json.dumps(report, indent=2))