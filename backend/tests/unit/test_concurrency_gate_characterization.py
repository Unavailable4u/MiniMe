"""
tests/unit/test_concurrency_gate_characterization.py: PV-15 step 13a.

Characterization tests for eo/concurrency_gate.run_gated(), written BEFORE its
internals were rewritten (the guide, PV-15 13a). They pin the contract that
its two live callers rely on (eo/executor.py parallel groups and
agents/hardware_speccer.py price fan-out) and use only step=None tasks, so
they pass unchanged on the old reservation-based gate and on the new plain
thread-pool gate:

  * one Future per task, in the SAME order as `tasks`; ordinary
    concurrent.futures.Future objects;
  * run_gated() returns without waiting for the tasks;
  * one failing task never cancels the others; its exception comes out of
    that task's own future (BaseException included);
  * a future cancelled before it runs never runs its call();
  * the caller's usage scope (user, surface, session) and run mode follow the
    call onto the pool threads;
  * at most _MAX_POOL_WORKERS threads, and the whole batch still completes;
  * GatedTask keeps its three fields (call, step, label);
  * session_id is accepted and optional.
"""
import threading
import time
from concurrent.futures import Future

import pytest

from eo import concurrency_gate, run_settings, usage_context
from eo.concurrency_gate import GatedTask, run_gated


def _results(futures, timeout=10.0):
    return [f.result(timeout=timeout) for f in futures]


def test_empty_task_list_returns_an_empty_list():
    assert run_gated([]) == []
    assert run_gated([], session_id="s") == []


def test_returns_one_plain_future_per_task_in_task_order():
    tasks = [GatedTask(call=(lambda i=i: i * 10), step=None) for i in range(6)]
    futures = run_gated(tasks, session_id="order")
    assert len(futures) == 6
    assert all(isinstance(f, Future) for f in futures)
    assert _results(futures) == [0, 10, 20, 30, 40, 50]


def test_result_order_follows_task_order_not_completion_order():
    delays = [0.15, 0.0, 0.08, 0.0]
    tasks = [GatedTask(call=(lambda d=d, i=i: (time.sleep(d), i)[1]), step=None)
             for i, d in enumerate(delays)]
    assert _results(run_gated(tasks)) == [0, 1, 2, 3]


def test_returns_before_the_tasks_finish():
    release = threading.Event()
    started = threading.Event()

    def _slow():
        started.set()
        release.wait(timeout=10)
        return "late"

    futures = run_gated([GatedTask(call=_slow, step=None)])
    try:
        assert not futures[0].done()  # run_gated did not block on the task
        assert started.wait(timeout=5)
    finally:
        release.set()
    assert futures[0].result(timeout=5) == "late"


def test_one_failing_task_does_not_cancel_the_others():
    def _boom():
        raise ValueError("task failed")

    tasks = [
        GatedTask(call=lambda: "a", step=None),
        GatedTask(call=_boom, step=None),
        GatedTask(call=lambda: "c", step=None),
    ]
    futures = run_gated(tasks)
    assert futures[0].result(timeout=10) == "a"
    with pytest.raises(ValueError, match="task failed"):
        futures[1].result(timeout=10)
    assert futures[2].result(timeout=10) == "c"
    assert isinstance(futures[1].exception(timeout=10), ValueError)


def test_a_base_exception_is_captured_into_the_future_too():
    def _exit():
        raise SystemExit(3)

    futures = run_gated([GatedTask(call=_exit, step=None),
                         GatedTask(call=lambda: "still runs", step=None)])
    assert isinstance(futures[0].exception(timeout=10), SystemExit)
    assert futures[1].result(timeout=10) == "still runs"


def test_a_future_cancelled_before_it_runs_never_runs_its_call():
    gate_open = threading.Event()
    ran = []

    def _blocker():
        gate_open.wait(timeout=10)
        return "blocker"

    # One worker would be needed to make this deterministic, so queue more
    # tasks than the pool has threads.
    old = concurrency_gate._MAX_POOL_WORKERS
    concurrency_gate._MAX_POOL_WORKERS = 1
    try:
        tasks = [GatedTask(call=_blocker, step=None),
                 GatedTask(call=lambda: ran.append("second"), step=None)]
        futures = run_gated(tasks)
        time.sleep(0.1)
        cancelled = futures[1].cancel()
    finally:
        concurrency_gate._MAX_POOL_WORKERS = old
        gate_open.set()
    assert futures[0].result(timeout=10) == "blocker"
    if cancelled:
        assert futures[1].cancelled()
        assert ran == []
    else:  # lost the race: it ran normally, which is also a valid outcome
        assert futures[1].result(timeout=10) is None


def test_the_callers_usage_scope_follows_the_call_onto_pool_threads():
    """The credit ledger attributes an LLM call made inside a task to the
    PARENT's session and user; contextvars do not cross into pool threads."""
    def _who():
        ctx = usage_context.current()
        return None if ctx is None else (ctx.user_id, ctx.surface, ctx.session_id)

    with usage_context.scope("user-1", "web", "sess-1"):
        futures = run_gated([GatedTask(call=_who, step=None) for _ in range(3)])
    assert _results(futures) == [("user-1", "web", "sess-1")] * 3


def test_without_a_usage_scope_the_task_sees_none():
    futures = run_gated([GatedTask(call=usage_context.current, step=None)])
    assert _results(futures) == [None]


def test_the_run_mode_follows_the_call_onto_pool_threads():
    with run_settings.scope("char-sess", "beast"):
        futures = run_gated([GatedTask(call=run_settings.current, step=None) for _ in range(3)])
    got = _results(futures)
    assert [g.mode for g in got] == ["beast"] * 3
    assert {g.session_id for g in got} == {"char-sess"}


def test_a_large_batch_completes_under_a_small_thread_cap(monkeypatch):
    monkeypatch.setattr(concurrency_gate, "_MAX_POOL_WORKERS", 3)
    lock = threading.Lock()
    live = {"now": 0, "peak": 0}

    def _task(i):
        with lock:
            live["now"] += 1
            live["peak"] = max(live["peak"], live["now"])
        time.sleep(0.01)
        with lock:
            live["now"] -= 1
        return i

    futures = run_gated([GatedTask(call=(lambda i=i: _task(i)), step=None) for i in range(15)])
    assert _results(futures) == list(range(15))
    assert live["peak"] <= 3


def test_the_pool_is_never_larger_than_the_number_of_tasks():
    seen = set()
    barrier_lock = threading.Lock()

    def _name():
        with barrier_lock:
            seen.add(threading.current_thread().name)
        time.sleep(0.05)

    _results(run_gated([GatedTask(call=_name, step=None) for _ in range(2)]))
    assert len(seen) <= 2


def test_gated_task_keeps_its_fields_and_defaults():
    task = GatedTask(call=lambda: 1)
    assert task.step is None and task.label is None
    task = GatedTask(call=len, step={"provider": "groq"}, label="x")
    assert (task.call, task.step, task.label) == (len, {"provider": "groq"}, "x")
    assert GatedTask.__slots__ == ("call", "label", "step")


def test_session_id_is_optional_and_accepted():
    assert _results(run_gated([GatedTask(call=lambda: 1, step=None)])) == [1]
    assert _results(run_gated([GatedTask(call=lambda: 2, step=None)], session_id="abc")) == [2]
