"""
eo/concurrency_gate.py: the fan-out helper for parallel work.

PV-15 (13a) rewrote the inside of this module and kept its public surface:
`GatedTask` (same fields) and `run_gated(tasks, session_id=None)` (same
signature, same return type, same error behaviour). The two live callers are
eo/executor.py (parallel groups) and agents/hardware_speccer.py (price fan-out).

What it used to do: look at each task's designated ledger candidate BEFORE
starting its thread, reserve a slot with `rate_ledger.reserve()`, and re-scan
the queued tasks whenever one finished. That bookkeeping belonged to the
free-tier, many-key design and is gone with `utils/rate_ledger.py`.

What it does now: every task runs on a thread pool bounded by the number of
tasks and by `_MAX_POOL_WORKERS`. The task's own LLM call goes through
`utils.llm_client.generate_text`, which leases a key from the balancer
(`utils/key_balancer.py`, PV-14) and waits for a free key for a bounded time,
so this module no longer limits anything itself.

Contract (pinned by tests/unit/test_concurrency_gate_characterization.py):

  * `run_gated()` returns immediately with one ordinary
    `concurrent.futures.Future` per task, in the SAME order as `tasks`;
  * one failing task never cancels the others; its exception (any
    BaseException) comes out of that task's own future;
  * a future cancelled before it starts never runs its call();
  * the caller's usage scope (`eo.usage_context`) and run mode
    (`eo.run_settings`) are re-entered on the pool thread, because contextvars
    do not cross into pool threads. Without the first, LLM calls without a
    session id would be metered as "system" and the credit ledger would
    attribute them to nobody.
"""
import contextlib
import os
import sys
from concurrent.futures import Future, ThreadPoolExecutor

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from eo import run_settings  # PV-08: the run mode follows the call onto the pool thread
from eo import usage_context  # S01: so does the usage scope

# Upper bound on real OS threads a single run_gated() call will start,
# whatever the length of `tasks` (a pathologically long list must not create
# one thread per item). Every call site sits well below it.
_MAX_POOL_WORKERS = 32


class GatedTask:
    """One unit of work for run_gated().

    call: zero-argument callable that does the real work (a closure or
        functools.partial over whatever the caller's own per-item function
        needs; run_gated() never calls it with arguments).

    step: kept for compatibility with the callers, which still pass a chain
        step (or None). Since PV-15 nothing here reads it: the key is chosen
        by the balancer when the task's own LLM call runs.

    label: optional, for logging only.
    """
    __slots__ = ("call", "label", "step")

    def __init__(self, call, step: "dict | None" = None, label: str = None):
        self.call = call
        self.step = step
        self.label = label


def run_gated(tasks: "list[GatedTask]", session_id: str = None) -> "list[Future]":
    """Drop-in replacement for a raw `with ThreadPoolExecutor(...) as executor:
    futures = [executor.submit(...) for ...]` block. Returns a list of
    concurrent.futures.Future objects, one per task, in the SAME order as
    `tasks`, so an existing call site's `as_completed(futures)` /
    `future.result()` pattern works unchanged. Like executor.submit(), it
    returns immediately.

    session_id is accepted for parity with the other role-driven helpers
    (worker_pool._select_workers(), dynamic_chain.build_fallback_chain()) and
    is not used.
    """
    if not tasks:
        return []

    # Pool workers start with an empty contextvars context, so capture the
    # caller's usage scope and run mode here and re-enter them around each task.
    usage_scope = usage_context.current()
    run_scope = run_settings.current()

    def _run_one(task: GatedTask):
        with contextlib.ExitStack() as stack:
            if usage_scope is not None:
                stack.enter_context(
                    usage_context.scope(usage_scope.user_id, usage_scope.surface, usage_scope.session_id))
            if run_scope is not None:
                stack.enter_context(run_settings.scope(run_scope.session_id, run_scope.mode))
            return task.call()

    pool = ThreadPoolExecutor(
        max_workers=min(max(len(tasks), 1), _MAX_POOL_WORKERS),
        thread_name_prefix="concurrency_gate",
    )
    try:
        futures = [pool.submit(_run_one, task) for task in tasks]
    finally:
        # Do not wait for the tasks here: the caller blocks on the returned
        # futures itself. Every task is already queued, so its threads finish
        # them and exit.
        pool.shutdown(wait=False)
    return futures
