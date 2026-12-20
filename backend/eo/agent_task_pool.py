"""
eo/agent_task_pool.py — dedicated thread pool for long-running agent
task execution, separate from the AnyIO thread limiter that backs
Starlette's run_in_threadpool (api/server.py's APP_THREAD_POOL_SIZE).

perf audit §4.6 / priority #9, item 6 (B1 from the wider audit): before
this module existed, every `def` route in api/routes/tasks.py --
post_task, post_task_preview, post_task_confirm, post_resume,
post_task_from_template -- ran on the exact same 20-token AnyIO thread
limiter as every cheap, fast sync route elsewhere in the app (auth
checks, quota reads, role/skill lookups, etc.). A handful of
multi-minute agent runs could fully occupy that limiter, and every
unrelated fast request would queue behind them -- the two workloads
have completely different concurrency needs (agent runs: few,
long-lived, CPU/IO-light-but-slow; fast routes: many, short-lived) but
shared one undifferentiated budget. Sizing that shared budget correctly
for both was never really possible: big enough for fast-route burst
traffic meant leaving room for a fast route to get starved by long
agent runs, and small enough to bound agent-run concurrency meant
capping fast-route throughput too.

This module gives agent task execution its own pool, sized
independently via AGENT_TASK_POOL_SIZE, so api/server.py's
APP_THREAD_POOL_SIZE goes back to serving only what it was actually
sized for (see that file's own comment) -- fast, DB-pool-bound sync
routes -- while agent runs get a separate, deliberately smaller budget
that reflects how many of them should realistically run at once, not
how many threads happen to be free on the shared limiter.

Routes call run_in_agent_pool(fn, *args, **kwargs) from an `async def`
handler (see api/routes/tasks.py) instead of being a plain `def` that
Starlette would otherwise silently hand to the shared limiter.

Same "counters + Sentry breadcrumb on saturation" shape as eo/db.py's
_getconn_with_timeout()/get_pool_stats() -- deliberately mirrored so
this pool and the DB pool are read the same way (see
api/routes/system.py's /api/system/agent-pool-stats, alongside
/api/system/db-pool-stats) when deciding whether either ceiling needs
raising.
"""
import asyncio
import contextvars
import os
import time
from concurrent.futures import ThreadPoolExecutor

import sentry_sdk

from memory.bus import incr as _bus_incr
from memory.bus import read as _bus_read

from eo import run_guard  # NEW — audit fix 2026-09-25: cancels the orphaned worker thread on timeout

# How many agent tasks (run_task/preview_task/confirm_task/resume_graph/
# run_task_from_template) may execute concurrently, independent of
# api/server.py's APP_THREAD_POOL_SIZE. Deliberately much smaller than
# that default (20) -- these are long-lived runs, not brief request
# handlers, and each one already fans out its own LLM calls (rate-limited
# separately by the key balancer, utils/key_balancer.py); this bounds how many
# can be *mid-run* at once, not how much LLM throughput each gets.
# Tune based on /api/system/agent-pool-stats' queued/saturated numbers
# under real traffic, same as DB_POOL_MAX / APP_THREAD_POOL_SIZE.
AGENT_TASK_POOL_SIZE = int(os.getenv("AGENT_TASK_POOL_SIZE", "8"))

_executor = ThreadPoolExecutor(
    max_workers=AGENT_TASK_POOL_SIZE,
    thread_name_prefix="agent-task",
)

# Perf audit item #6/§3.2: a plain ThreadPoolExecutor's backing queue
# (a queue.SimpleQueue) has no maxsize -- nothing previously capped how
# many submissions could pile up beyond AGENT_TASK_POOL_SIZE concurrent
# workers, so a burst of submissions just queued indefinitely with no
# rejection or shedding. This is a soft cap checked at submit time (not
# a true blocking bounded queue -- ThreadPoolExecutor doesn't expose a
# maxsize= constructor arg to bound its internal SimpleQueue directly),
# but it's enough to turn "queues forever, caller has no idea its
# request is still sitting there" into an immediate 503 the client can
# retry or give up on -- same posture eo/db.py already takes on
# connection-pool exhaustion. Chosen as the straightforward default
# rather than moving agent-task execution to a real background worker
# (the alternative this section named); re-evaluate against
# /api/system/agent-pool-stats' queued_rate once this is live, per that
# section's own recommendation, before raising or removing this cap.
AGENT_TASK_MAX_QUEUE_DEPTH = int(os.getenv("AGENT_TASK_MAX_QUEUE_DEPTH", "50"))

# Perf audit item #7/§3.4: utils/llm_client.py's own per-step ceilings
# (MAX_CHAIN_STEPS, the rate-limit/ledger wait budgets, etc.) bound
# each individual retry/wait, but nothing above generate_text() ever
# bounded the WHOLE call -- that section measured a genuinely
# multi-minute worst case across a 3-step fallback chain. 600s is a
# deliberately generous default, comfortably above that measured worst
# case, so this only fires on a call that's actually stuck, not merely
# slow.
#
# CHANGED — 2026-09-27: raised from 300s to 600s (longer/multi-role
# runs were routinely tripping the old ceiling well before they were
# actually stuck). Safe to raise now that hitting this deadline no
# longer just abandons the run: eo/executor.py's own `except RunStopped`
# checkpoints (2026-09-27 deadline-resume fix, same date) turn a
# deadline hit into a resumable pause instead of a silent, unresumable
# cancel, so a longer ceiling costs the person more wall-clock wait
# before that pause happens, not more lost work if it does. Override
# via env if your own /api/task SLA needs it tighter (or looser).
AGENT_TASK_WALL_CLOCK_DEADLINE_SECONDS = float(
    os.getenv("AGENT_TASK_WALL_CLOCK_DEADLINE_SECONDS", "600")
)

# NEW — 2026-09-27 deadline-resume fix. Setting the cancel flag doesn't
# stop the orphaned thread instantly -- it stops at its own NEXT
# cooperative checkpoint (eo/executor.py's two `except RunStopped`
# blocks), which is usually near-instant but, mid-role, can be as far
# away as "whichever in-flight provider HTTP call currently has the
# thread" (raise_if_stopped() is only polled BEFORE each attempt in
# utils/llm_client.py's fallback chain, not during one). This is a
# short SECOND wait, after the flag is set, for that checkpoint to
# land: if the thread reaches it in time, run_in_agent_pool() below
# returns the real {"status": "paused", ...} result instead of raising
# AgentTaskTimeout -- so the HTTP response looks exactly like any other
# pause (approval_roles, manual, token-budget), and the frontend's
# existing `data.status === "paused"` handling (WorkspaceDockContext.jsx's
# sendTask/resumeRun) shows the Resume affordance with no changes needed
# on that side at all. If the checkpoint DOESN'T land within this grace
# window either (the thread is still stuck inside a single slow call),
# this still falls back to today's 504 -- but the checkpoint keeps
# running in the background regardless, and usually reaches
# paused_execution:{session_id} moments later anyway (see
# eo/executor.py's own comment on that residual gap: the person's next
# POST /api/resume for this session_id picks it up even though this
# particular HTTP request never saw it).
AGENT_TASK_DEADLINE_GRACE_SECONDS = float(
    os.getenv("AGENT_TASK_DEADLINE_GRACE_SECONDS", "30")
)


class AgentPoolSaturated(Exception):
    """Raised by run_in_agent_pool() when the in-process queue is
    already at or beyond AGENT_TASK_MAX_QUEUE_DEPTH at submit time.

    Carries `retry_after` (seconds) so the caller can tell the client
    how long to back off -- same shape as eo/db.py's
    DatabaseUnavailable, which api/server.py's exception handler for
    this exception deliberately mirrors."""

    def __init__(self, retry_after: float = 5.0):
        self.retry_after = retry_after
        super().__init__(
            f"agent task pool queue is saturated "
            f"(AGENT_TASK_MAX_QUEUE_DEPTH={AGENT_TASK_MAX_QUEUE_DEPTH}); "
            f"retry after ~{retry_after:.0f}s"
        )


class AgentTaskTimeout(Exception):
    """Raised by run_in_agent_pool() when a single call exceeds
    AGENT_TASK_WALL_CLOCK_DEADLINE_SECONDS.

    Audit fix 2026-09-25: run_in_agent_pool() now sets eo/run_guard.py's
    cancel flag for this session the moment the deadline fires (see the
    `except asyncio.TimeoutError` branch below) -- Python's
    ThreadPoolExecutor still has no hard-cancel primitive for a thread
    that's already running, but every cooperative checkpoint that matters
    (utils/llm_client.py before each provider call, eo/executor.py before
    each role) polls run_guard.raise_if_stopped() and unwinds within a
    few hundred milliseconds of the NEXT checkpoint, instead of the task
    running to completion 30+ minutes later as an orphan competing for
    the same rate-limited keys as any retry the caller makes."""

    def __init__(self, timeout_seconds: float):
        self.timeout_seconds = timeout_seconds
        super().__init__(
            f"agent task exceeded its {timeout_seconds:.0f}s wall-clock deadline"
        )

# Same key-naming/versioning convention as eo/db.py's _STATS_*_KEY
# constants -- a global, Redis-backed, cross-restart tally rather than
# in-process counters that reset on every deploy.
_STATS_STARTED_KEY = "agent_pool:stats:v1:started"
_STATS_QUEUED_KEY = "agent_pool:stats:v1:queued_on_submit"
_STATS_TTL_SECONDS = 60 * 60 * 24 * 30  # 30 days, matches eo/db.py

# Below this measured queue-wait, a submission counts as "started
# immediately" rather than "queued" -- mirrors eo/db.py's
# _IMMEDIATE_THRESHOLD_SECONDS bucketing rationale exactly (a few
# milliseconds of scheduling jitter isn't the same signal as genuinely
# waiting behind a full pool).
_IMMEDIATE_THRESHOLD_SECONDS = 0.01

# Only fire one Sentry breadcrumb per this many seconds while the pool
# stays saturated, so a long queue-up doesn't spam Sentry once per
# request -- same "signal, not noise" reasoning as everywhere else this
# codebase rate-limits its own alerting (see utils/llm_client.py).
_SATURATION_ALERT_COOLDOWN_SECONDS = 60
_last_saturation_alert_at = 0.0


async def run_in_agent_pool(fn, /, *args, **kwargs):
    """Runs fn(*args, **kwargs) on the dedicated agent-task executor and
    awaits the result, instead of Starlette's default run_in_threadpool
    (which would otherwise share api/server.py's APP_THREAD_POOL_SIZE
    limiter with every fast sync route in the app -- see this module's
    own docstring for why that's the problem this exists to fix).

    Call sites: api/routes/tasks.py's post_task / post_task_preview /
    post_task_confirm / post_resume / post_task_from_template, each now
    `async def` so this can be awaited directly instead of the route
    itself running synchronously on the shared limiter.

    Perf audit follow-up (registry.py N+1, part 2): a bare
    `loop.run_in_executor(executor, func)` does NOT propagate the
    calling coroutine's contextvars into the executor thread -- unlike
    Starlette's own run_in_threadpool (AnyIO) and unlike
    asyncio.to_thread() (3.9+), neither of which this codebase's sync
    routes used to go through by accident, this call was a bare
    `executor.submit(func)` with no context wrapper. Confirmed
    empirically: a contextvar set before the call reads back as its
    *default* inside the worker thread, not the value that was set.

    That silently broke eo/registry.py's `_role_prompts_cache_ctx`
    (the per-run role-prompts cache _load_prompts() checks before
    hitting Redis -- see that module's own comment) for every real
    task, since staff_task()/generic_worker.py's role-prompt reads all
    happen *inside* run_task() et al, which is to say inside whatever
    this function hands to the executor. Every hired role went back to
    a fresh Redis read, the exact N+1 the original registry.py fix
    eliminated -- just relocated here. It also affects
    memory/bus.py's `_app_slug_ctx` the same way (same mechanism, same
    blind spot; more of a correctness concern there than a perf one).

    Fix: capture the caller's context with contextvars.copy_context()
    and run fn *inside* that captured context via ctx.run(), so every
    contextvar the caller had set (registry.py's cache, bus.py's
    app-slug scope, anything else using this pattern) is visible to
    code running on the dedicated executor thread, exactly as it would
    have been under Starlette's run_in_threadpool.

    Perf audit item #6/§3.2: raises AgentPoolSaturated instead of
    submitting when the in-process queue is already at
    AGENT_TASK_MAX_QUEUE_DEPTH -- see that exception's own docstring.

    Perf audit item #7/§3.4: the wait below is now bounded by
    asyncio.wait_for(), so a single call can never block its caller
    past AGENT_TASK_WALL_CLOCK_DEADLINE_SECONDS -- see AgentTaskTimeout's
    own docstring for exactly what that does and doesn't guarantee.
    """
    global _last_saturation_alert_at

    t0 = time.monotonic()
    active = len(_executor._threads) if _executor._threads else 0
    queue_depth = _executor._work_queue.qsize()
    likely_queued = active >= AGENT_TASK_POOL_SIZE and queue_depth > 0

    if queue_depth >= AGENT_TASK_MAX_QUEUE_DEPTH:
        sentry_sdk.capture_message(
            f"eo.agent_task_pool: rejecting submit -- queue_depth={queue_depth} "
            f"at or beyond AGENT_TASK_MAX_QUEUE_DEPTH={AGENT_TASK_MAX_QUEUE_DEPTH}",
            level="warning",
        )
        raise AgentPoolSaturated()

    loop = asyncio.get_running_loop()
    ctx = contextvars.copy_context()
    future = loop.run_in_executor(_executor, lambda: ctx.run(fn, *args, **kwargs))

    if likely_queued:
        now = time.monotonic()
        if now - _last_saturation_alert_at > _SATURATION_ALERT_COOLDOWN_SECONDS:
            _last_saturation_alert_at = now
            sentry_sdk.capture_message(
                f"eo.agent_task_pool: pool saturated at submit time "
                f"(AGENT_TASK_POOL_SIZE={AGENT_TASK_POOL_SIZE}, "
                f"queue_depth={queue_depth}) -- new task queued behind "
                f"running ones",
                level="warning",
            )

    # Audit fix 2026-09-25: session_id is a kwarg on every real call site
    # (run_task/preview_task/resume_graph/run_task_from_template all take
    # one) -- grabbed here, before the try/except, purely so the timeout
    # branch below can tell the orphaned thread to stop.
    _session_id_for_cancel = kwargs.get("session_id")

    try:
        result = await asyncio.wait_for(future, timeout=AGENT_TASK_WALL_CLOCK_DEADLINE_SECONDS)
    except asyncio.TimeoutError as exc:
        if _session_id_for_cancel:
            run_guard.request_cancel(
                _session_id_for_cancel,
                reason=f"HTTP request exceeded its {AGENT_TASK_WALL_CLOCK_DEADLINE_SECONDS:.0f}s deadline")
        # NEW — 2026-09-27 deadline-resume fix: give the now-cancelled
        # thread AGENT_TASK_DEADLINE_GRACE_SECONDS to reach its own next
        # checkpoint and actually return (paused, or even a genuine late
        # completion) before giving up on it for good -- see this
        # module's own comment on AGENT_TASK_DEADLINE_GRACE_SECONDS for
        # why this is worth the extra wait. Still the SAME future/thread;
        # this is not a second attempt, just a longer patience window on
        # the one already running.
        try:
            result = await asyncio.wait_for(future, timeout=AGENT_TASK_DEADLINE_GRACE_SECONDS)
        except asyncio.TimeoutError:
            raise AgentTaskTimeout(AGENT_TASK_WALL_CLOCK_DEADLINE_SECONDS) from exc
    finally:
        waited = time.monotonic() - t0
        stats_key = _STATS_QUEUED_KEY if waited >= _IMMEDIATE_THRESHOLD_SECONDS else _STATS_STARTED_KEY
        _bus_incr(stats_key, ex=_STATS_TTL_SECONDS)

    return result


def get_agent_pool_stats() -> dict:
    """Mirrors eo/db.py's get_pool_stats() shape -- see
    api/routes/system.py's /api/system/agent-pool-stats. Read this
    before raising or lowering AGENT_TASK_POOL_SIZE: a queued count
    that's high relative to started_immediately means agent runs are
    routinely waiting on each other, which is either "working as
    designed, this is the deliberate concurrency cap" or "raise the
    cap" depending on how long the queue-waits actually run relative to
    an individual task's own duration -- this module doesn't have
    enough information to tell those apart on its own, hence surfacing
    the raw counts rather than guessing at a threshold.
    """
    started = _bus_read(_STATS_STARTED_KEY, default=0) or 0
    queued = _bus_read(_STATS_QUEUED_KEY, default=0) or 0
    total = started + queued
    return {
        "started_immediately": started,
        "queued_on_submit": queued,
        "queued_rate": (queued / total) if total else None,
        "agent_task_pool_size": AGENT_TASK_POOL_SIZE,
        "in_process_active_threads": len(_executor._threads) if _executor._threads else 0,
        "in_process_queue_depth": _executor._work_queue.qsize(),
    }
