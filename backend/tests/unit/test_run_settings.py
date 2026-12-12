"""
tests/unit/test_run_settings.py -- PV-08 (provider_consolidation_guide.md, PV-08).

eo/run_settings.py answers "which run mode is this LLM call part of", for
utils/llm_client.py, the way eo/usage_context.py answers "whose call is it":
a context variable as the fast path, a binding by session id as the fallback
for ThreadPoolExecutor workers (contextvars do not cross into them).

Also pins the places that open a scope (task_runner entry points,
execute_graph, resume_graph) or carry it onto a pool thread
(concurrency_gate.run_gated, panel.run_panel).

Run standalone:
    python -m pytest tests/unit/test_run_settings.py -v
"""
import inspect
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock

import pytest

from eo import concurrency_gate, executor, model_catalog, panel
from eo import run_settings as rs
from eo.concurrency_gate import GatedTask, run_gated


# ---------------------------------------------------------------------------
# 1. mode_for / scope on the calling thread.
# ---------------------------------------------------------------------------

def test_nothing_bound_is_auto():
    assert rs.mode_for("sess") == "auto"
    assert rs.mode_for() == "auto"
    assert rs.current() is None


def test_the_five_modes_are_the_catalogs():
    assert set(rs.RUN_MODES) == set(model_catalog.RUN_MODES)
    assert rs.DEFAULT_MODE == model_catalog.DEFAULT_RUN_MODE == "auto"


@pytest.mark.parametrize("mode", model_catalog.RUN_MODES)
def test_scope_sets_each_mode_and_ends_with_the_block(mode):
    with rs.scope("s1", mode) as settings:
        assert rs.mode_for() == mode
        assert rs.mode_for("s1") == mode
        assert (settings.mode, settings.session_id) == (mode, "s1")
    assert rs.mode_for("s1") == "auto"
    assert rs.current() is None


@pytest.mark.parametrize("raw, expected", [
    ("beast", "beast"), ("  Expert ", "expert"), ("FAST", "fast"), ("Simple", "simple"), ("AUTO", "auto"),
])
def test_the_mode_is_case_insensitive_and_stripped(raw, expected):
    with rs.scope("s1", raw):
        assert rs.mode_for("s1") == expected


@pytest.mark.parametrize("raw", [None, "", "   ", "turbo", "beast!", 3, ["beast"], object()])
def test_a_mode_that_is_not_one_of_the_five_is_auto(raw):
    assert rs.normalize_mode(raw) == "auto"
    with rs.scope("s1", raw):
        assert rs.mode_for() == "auto"
        assert rs.mode_for("s1") == "auto"


def test_a_scope_ends_even_when_the_body_raises():
    with pytest.raises(RuntimeError):
        with rs.scope("s1", "expert"):
            raise RuntimeError("boom")
    assert rs.mode_for("s1") == "auto"
    assert rs.current() is None


def test_a_nested_scope_overrides_and_restores():
    with rs.scope("s1", "simple"):
        with rs.scope("s1", "beast"):
            assert rs.mode_for() == "beast"
            assert rs.mode_for("s1") == "beast"
        assert rs.mode_for() == "simple"
        assert rs.mode_for("s1") == "simple"      # the inner unbind left the outer binding
    assert rs.mode_for("s1") == "auto"


def test_a_scope_without_a_session_id_binds_nothing_by_id():
    with rs.scope(None, "beast"):
        assert rs.mode_for() == "beast"
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(rs.mode_for, "anything").result() == "auto"


# ---------------------------------------------------------------------------
# 2. bind / unbind.
# ---------------------------------------------------------------------------

def test_bind_and_unbind():
    rs.bind("b1", "beast")
    try:
        assert rs.mode_for("b1") == "beast"
        assert rs.mode_for("other") == "auto"
    finally:
        rs.unbind("b1")
    assert rs.mode_for("b1") == "auto"


def test_unbind_is_a_no_op_for_an_unbound_id_and_bind_ignores_a_blank_id():
    rs.unbind("never-bound")
    rs.bind("", "beast")
    rs.bind(None, "beast")
    assert rs.mode_for("") == "auto"


def test_bind_normalizes_the_mode():
    rs.bind("b2", "turbo")
    try:
        assert rs.mode_for("b2") == "auto"
    finally:
        rs.unbind("b2")


def test_unbind_removes_the_latest_binding():
    rs.bind("b3", "fast")
    rs.bind("b3", "beast")
    assert rs.mode_for("b3") == "beast"
    rs.unbind("b3")
    assert rs.mode_for("b3") == "fast"
    rs.unbind("b3")
    assert rs.mode_for("b3") == "auto"


# ---------------------------------------------------------------------------
# 3. Pool threads: the session binding.
# ---------------------------------------------------------------------------

def test_a_pool_worker_that_has_only_the_session_id_sees_the_runs_mode():
    with rs.scope("s1", "expert"):
        with ThreadPoolExecutor(max_workers=2) as pool:
            assert pool.submit(rs.mode_for, "s1").result() == "expert"


def test_a_pool_worker_with_no_session_id_cannot_find_the_run():
    with rs.scope("s1", "expert"):
        with ThreadPoolExecutor(max_workers=2) as pool:
            assert pool.submit(rs.mode_for, None).result() == "auto"


def test_two_runs_with_different_modes_at_once_do_not_see_each_other():
    ready = threading.Barrier(3)
    release = threading.Event()
    seen = {}

    def run(session_id, mode):
        with rs.scope(session_id, mode):
            ready.wait(timeout=5)
            release.wait(timeout=5)

    threads = [threading.Thread(target=run, args=a) for a in (("run-a", "fast"), ("run-b", "beast"))]
    for t in threads:
        t.start()
    ready.wait(timeout=5)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            seen["a"] = pool.submit(rs.mode_for, "run-a").result()
            seen["b"] = pool.submit(rs.mode_for, "run-b").result()
            seen["c"] = pool.submit(rs.mode_for, "run-c").result()
    finally:
        release.set()
        for t in threads:
            t.join(timeout=5)
    assert seen == {"a": "fast", "b": "beast", "c": "auto"}
    assert rs.mode_for("run-a") == rs.mode_for("run-b") == "auto"       # gone after the scopes exit


def test_each_thread_has_its_own_scope():
    seen = {}
    gate = threading.Barrier(2)

    def run(mode):
        with rs.scope(None, mode):
            gate.wait(timeout=5)
            seen[mode] = rs.mode_for()
            gate.wait(timeout=5)

    threads = [threading.Thread(target=run, args=(m,)) for m in ("fast", "beast")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
    assert seen == {"fast": "fast", "beast": "beast"}


def test_two_live_scopes_on_one_session_the_later_wins_and_one_warning_is_logged(caplog):
    first_in, second_in, release = threading.Event(), threading.Event(), threading.Event()
    seen = {}

    def first():
        with rs.scope("contested", "fast"):
            first_in.set()
            second_in.wait(timeout=5)
            release.wait(timeout=5)

    def second():
        first_in.wait(timeout=5)
        with rs.scope("contested", "beast"):
            second_in.set()
            release.wait(timeout=5)

    threads = [threading.Thread(target=first), threading.Thread(target=second)]
    with caplog.at_level("WARNING", logger="eo.run_settings"):
        for t in threads:
            t.start()
        second_in.wait(timeout=5)
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                seen["first"] = pool.submit(rs.mode_for, "contested").result()
                pool.submit(rs.mode_for, "contested").result()
        finally:
            release.set()
            for t in threads:
                t.join(timeout=5)
    assert seen["first"] == "beast"
    assert len([r for r in caplog.records if "contested" in r.getMessage()]) == 1
    assert rs.mode_for("contested") == "auto"


def test_the_same_mode_twice_on_one_session_is_not_a_conflict(caplog):
    """task_runner binds, then execute_graph binds again inside it."""
    with caplog.at_level("WARNING", logger="eo.run_settings"):
        with rs.scope("same", "expert"):
            with rs.scope("same", "expert"):
                assert rs.mode_for("same") == "expert"
    assert not [r for r in caplog.records if "same" in r.getMessage()]


def test_attach_session_makes_a_late_session_id_matchable():
    with rs.scope(None, "beast"):
        rs.attach_session("late")
        rs.attach_session("late")                       # idempotent
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(rs.mode_for, "late").result() == "beast"
        assert rs.current().session_id == "late"
    assert rs.mode_for("late") == "auto"                # released with the scope


def test_attach_session_is_a_no_op_without_a_scope_or_an_id():
    rs.attach_session("x")
    assert rs.mode_for("x") == "auto"
    with rs.scope(None, "beast"):
        rs.attach_session(None)
        rs.attach_session("")
        assert rs.current().session_id is None


def test_carry_moves_the_scope_to_another_thread_with_no_session_id():
    with rs.scope("s1", "beast"):
        wrapped = rs.carry(lambda: (rs.mode_for(), rs.current().session_id))
    with ThreadPoolExecutor(max_workers=1) as pool:
        assert pool.submit(wrapped).result() == ("beast", "s1")
    assert rs.current() is None


def test_carry_without_a_scope_returns_the_function_untouched():
    def fn():
        return 1
    assert rs.carry(fn) is fn


# ---------------------------------------------------------------------------
# 4. The `applied` decorator.
# ---------------------------------------------------------------------------

def test_applied_reads_mode_and_session_id_from_the_call():
    @rs.applied
    def entry(task_text, mode="auto", session_id=None):
        return rs.current()

    got = entry("t", mode="beast", session_id="s9")
    assert (got.mode, got.session_id) == ("beast", "s9")
    got = entry("t", "expert", "s8")                   # positional
    assert (got.mode, got.session_id) == ("expert", "s8")


def test_applied_with_no_mode_runs_in_auto_and_the_scope_is_gone_afterwards():
    @rs.applied
    def entry(task_text, mode=None, session_id=None):
        return rs.mode_for()

    assert entry("t") == "auto"
    assert entry("t", mode="turbo") == "auto"
    assert entry("t", mode="beast") == "beast"
    assert rs.mode_for() == "auto"


def test_applied_and_usage_context_attributed_compose_in_either_order():
    """task_runner stacks them as @applied over @attributed; both read the
    call's own arguments through inspect.signature, which follows __wrapped__."""
    from eo import usage_context

    @rs.applied
    @usage_context.attributed("web")
    def outer_applied(task_text, mode="auto", session_id=None, owner_id=None):
        return (usage_context.current().user_id, rs.mode_for(), rs.current().session_id)

    @usage_context.attributed("web")
    @rs.applied
    def outer_attributed(task_text, mode="auto", session_id=None, owner_id=None):
        return (usage_context.current().user_id, rs.mode_for(), rs.current().session_id)

    for entry in (outer_applied, outer_attributed):
        assert entry("t", mode="fast", session_id="s", owner_id="u1") == ("u1", "fast", "s")
        assert entry("t", "beast", "s2", "u2") == ("u2", "beast", "s2")


# ---------------------------------------------------------------------------
# 5. Counters.
# ---------------------------------------------------------------------------

def test_effort_counts_are_per_mode_and_level_and_a_snapshot_copy():
    rs.reset_counts()
    rs.count_call("fast", "min")
    rs.count_call("fast", "min")
    rs.count_call("beast", "high")
    snapshot = rs.effort_counts()
    assert snapshot == {"beast/high": 1, "fast/min": 2}
    snapshot["fast/min"] = 99
    assert rs.effort_counts()["fast/min"] == 2
    rs.reset_counts()
    assert rs.effort_counts() == {}


# ---------------------------------------------------------------------------
# 6. Where scopes are opened or carried (wiring).
# ---------------------------------------------------------------------------

def test_execute_graph_runs_its_loop_inside_the_run_mode(monkeypatch):
    seen = []

    def fake_loop(**kwargs):
        seen.append(rs.current())
        return {"status": "done"}

    monkeypatch.setattr(executor, "_run_loop", fake_loop)
    executor.execute_graph(["a"], role_names=["a"], task_text="t", session_id="sess-1", mode="Beast")
    assert (seen[0].mode, seen[0].session_id) == ("beast", "sess-1")
    assert rs.current() is None


def test_execute_graph_with_an_unknown_mode_runs_in_auto(monkeypatch):
    seen = []
    monkeypatch.setattr(executor, "_run_loop", lambda **kw: seen.append(rs.mode_for()) or {})
    executor.execute_graph(["a"], role_names=["a"], task_text="t", session_id="s", mode="turbo")
    assert seen == ["auto"]


def test_execute_graph_and_resume_graph_both_open_the_scope():
    assert "run_settings.scope(session_id, mode)" in inspect.getsource(executor.execute_graph)
    assert "run_settings.scope(session_id, mode)" in inspect.getsource(executor.resume_graph)


def test_a_resumed_run_binds_the_mode_it_was_started_with():
    """resume_graph() has no `mode` argument: it reads snapshot["mode"], and
    the scope it opens uses that same variable, before any LLM call."""
    source = inspect.getsource(executor.resume_graph)
    assert 'mode = snapshot["mode"]' in source
    opened = source.index("run_settings.scope(session_id, mode)")
    assert source.index('mode = snapshot["mode"]') < opened
    for call in ("generate_text(", "stream_completion("):
        assert call not in source[:opened]


def test_every_task_runner_entry_point_applies_the_run_mode():
    from api import task_runner
    source = inspect.getsource(task_runner)
    for name in ("run_task", "preview_task", "confirm_task", "run_task_from_template"):
        # `@usage_context.attributed(...)` stays directly above the def:
        # tests/static/test_usage_ledger_call_sites.py pins that exact shape.
        pattern = (r'@run_settings\.applied[^\n]*\n'
                   r'@usage_context\.attributed\("web"\)[^\n]*\n'
                   rf'def {name}\(')
        assert re.search(pattern, source), f"{name} must be decorated with @run_settings.applied"
    # The three entry points that mint their own session id attach it to both scopes.
    assert source.count("run_settings.attach_session(session_id)") == 3
    assert source.count("usage_context.attach_session(session_id)") == 3


def test_run_gated_carries_the_run_mode_onto_its_pool_threads(monkeypatch):
    monkeypatch.setattr(concurrency_gate.rate_ledger, "release_reservation", MagicMock())
    tasks = [GatedTask(call=(lambda: rs.current()), step=None) for _ in range(3)]
    with rs.scope("gate-sess", "expert"):
        futures = run_gated(tasks)
    results = [f.result(timeout=10) for f in futures]
    assert [r.mode for r in results] == ["expert"] * 3
    assert {r.session_id for r in results} == {"gate-sess"}


def test_run_gated_without_a_scope_runs_at_the_default():
    tasks = [GatedTask(call=(lambda: rs.current()), step=None)]
    assert [f.result(timeout=10) for f in run_gated(tasks)] == [None]


def test_the_panel_votes_run_in_the_run_mode(monkeypatch):
    seen = {}

    def fake_vote(label, task_text, chain):
        seen[label] = rs.current()
        return {"label": label}

    monkeypatch.setattr(panel, "_get_member_vote", fake_vote)
    monkeypatch.setattr(panel, "_synthesize", lambda votes, draft: {"votes": votes})
    with rs.scope("panel-sess", "beast"):
        panel.run_panel("task", {"draft": True})
    assert set(seen) == {"B", "C"}
    assert all(s is not None and s.mode == "beast" for s in seen.values())


# ---------------------------------------------------------------------------
# 7. Module hygiene.
# ---------------------------------------------------------------------------

def test_run_settings_imports_nothing_from_the_codebase():
    source = inspect.getsource(rs)
    imports = set(re.findall(r"^(?:from|import) ([A-Za-z_]+)", source, flags=re.M))
    assert imports <= {"contextlib", "contextvars", "functools", "inspect", "logging",
                       "threading", "collections", "dataclasses"}, imports
